"""
Comprehensive integration tests for API routes.

Tests cover:
- Driver routes (CRUD operations)
- Location routes (CRUD operations)
- Route routes (read and delete operations)
- Route group routes (CRUD operations)
- Error handling (404s, validation errors)
"""

import json
import logging
from collections.abc import AsyncGenerator
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app import create_app
from app.dependencies.auth import (
    DriverAccess,
    require_admin,
    require_self_driver_or_admin,
)
from app.dependencies.services import (
    get_google_maps_client,
    get_system_settings_service,
)
from app.models import get_session
from app.models.enum import NotePermission, ProgressEnum, RouteStatusEnum
from app.models.job import Job
from app.models.location import Location
from app.models.location_group import LocationGroup
from app.models.note_chain import NoteChain
from app.models.route import Route
from app.models.route_group import RouteGroup
from app.models.route_snapshot import RouteSnapshot
from app.models.route_stop import RouteStop
from app.models.route_stop_snapshot import RouteStopSnapshot
from app.services.implementations.system_settings_service import (
    SystemSettingsService,
)
from app.utilities.datetime_utils import today_local
from app.utilities.google_maps_client import GeocodeResult

IMPORT_COLUMN_MAP = {
    "contact_name": "Name",
    "guardian_name": "Guardian",
    "address": "Address",
    "delivery_group": "Delivery Group",
    "phone_primary": "Phone",
    "phone_secondary": "Secondary Phone",
    "num_children": "Children",
    "halal": "Halal",
    "dietary_restrictions": "Food Restrictions",
}


class FakeGoogleMapsClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def geocode_address(self, address: str) -> GeocodeResult | None:
        self.calls.append(address)
        if "Invalid" in address:
            return None
        formatted_address = (
            address if address.startswith("Formatted ") else f"Formatted {address}"
        )
        return GeocodeResult(
            formatted_address=formatted_address,
            place_id=f"place-{address}",
            latitude=43.0,
            longitude=-80.0,
            # "Imprecise" stands in for the real failure mode: Google answers
            # with a town or township centroid instead of a house.
            is_precise="Imprecise" not in address,
        )


def import_review_request(
    rows: list[dict[str, str]], delivery_type: str = "Family"
) -> dict[str, Any]:
    headers = [
        "Name",
        "Guardian",
        "Address",
        "Delivery Group",
        "Phone",
        "Secondary Phone",
        "Children",
        "Halal",
        "Food Restrictions",
    ]
    lines = [",".join(headers)]
    for row in rows:
        lines.append(",".join(row.get(header, "") for header in headers))
    return {
        "data": {
            "column_map": json.dumps(IMPORT_COLUMN_MAP),
            "delivery_type": delivery_type,
        },
        "files": {"file": ("locations.csv", "\n".join(lines).encode(), "text/csv")},
    }


class TestDriverRoutes:
    """Test suite for driver API routes."""

    @pytest.mark.asyncio
    async def test_get_drivers_empty(self, async_client: AsyncClient) -> None:
        """Test GET /drivers returns an empty paginated result."""
        response = await async_client.get("/drivers/")
        assert response.status_code == 200
        assert response.json() == {
            "items": [],
            "total": 0,
            "page": 1,
            "page_size": 50,
            "total_pages": 0,
        }

    @pytest.mark.asyncio
    async def test_initialize_driver(
        self,
        async_client: AsyncClient,
        sample_driver_data: dict[str, Any],
    ) -> None:
        """Test POST /drivers creates a new driver."""

        # We don't want to actually to send an email so we mock the call.
        # Authorization needs no patching: conftest overrides the role
        # dependencies outright.
        with patch(
            "app.services.implementations.email_dispatcher.EmailDispatcher.dispatch",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_dispatch:
            driver_register_data = {
                "first_name": sample_driver_data["first_name"],
                "last_name": sample_driver_data["last_name"],
                "email": "newdriver@example.com",
                "phone": sample_driver_data["phone"],
                "address": sample_driver_data["address"],
                "license_plate": sample_driver_data["license_plate"],
                "car_make_model": sample_driver_data["car_make_model"],
            }
            response = await async_client.post(
                "/drivers/initialize",
                json=driver_register_data,
                headers={"Authorization": "Bearer test-token"},
            )
            assert response.status_code == 201
            data = response.json()
            assert data["phone"] == "tel:+1-212-555-1234"
            assert data["license_plate"] == sample_driver_data["license_plate"]
            assert data["role"] == "driver"
            assert data["email"] == "newdriver@example.com"
            assert data["auth_id"] is None
            assert "driver_id" in data

            # Inviting the same email again is a 409, not a 500, and sends nothing.
            duplicate = await async_client.post(
                "/drivers/initialize",
                json=driver_register_data,
                headers={"Authorization": "Bearer test-token"},
            )
            assert duplicate.status_code == 409
            assert mock_dispatch.await_count == 1

    @pytest.mark.asyncio
    async def test_get_drivers_with_data(
        self, async_client: AsyncClient, test_driver: Any
    ) -> None:
        """Test GET /drivers returns paginated driver rows."""
        response = await async_client.get("/drivers/")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert str(data["items"][0]["driver_id"]) == str(test_driver.driver_id)
        assert data["items"][0]["is_active"] is False
        assert data["items"][0]["current_year_km"] == 0

    @pytest.mark.asyncio
    async def test_get_driver_by_id(
        self, async_client: AsyncClient, test_driver: Any
    ) -> None:
        """Test GET /drivers/{driver_id} returns specific driver."""
        response = await async_client.get(f"/drivers/{test_driver.driver_id}")
        assert response.status_code == 200
        data = response.json()
        assert str(data["driver_id"]) == str(test_driver.driver_id)
        assert data["phone"] == test_driver.phone

    @pytest.mark.asyncio
    async def test_get_driver_not_found(self, async_client: AsyncClient) -> None:
        """Test GET /drivers/{driver_id} returns 404 for non-existent driver."""
        fake_id = uuid4()
        response = await async_client.get(f"/drivers/{fake_id}")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_update_driver(
        self, async_client: AsyncClient, test_driver: Any
    ) -> None:
        """Test PUT /drivers/{driver_id} updates a driver."""
        update_data = {"address": "456 New Address St"}
        response = await async_client.put(
            f"/drivers/{test_driver.driver_id}", json=update_data
        )
        assert response.status_code == 200
        data = response.json()
        assert data["address"] == "456 New Address St"

    @pytest.mark.asyncio
    async def test_update_driver_clears_nullable_fields(
        self,
        async_client: AsyncClient,
        test_driver: Any,
        test_session: AsyncSession,
    ) -> None:
        """Test PUT /drivers/{driver_id} clears explicit null values."""
        test_driver.partner_driver_name = "Pat Partner"
        await test_session.commit()

        response = await async_client.put(
            f"/drivers/{test_driver.driver_id}",
            json={"partner_driver_name": None},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["partner_driver_name"] is None

    @pytest.mark.asyncio
    async def test_self_driver_updates_own_name_phone_and_address(
        self,
        client_with_overrides: Any,
        test_driver: Any,
        test_session: AsyncSession,
    ) -> None:
        """Self-driver update can edit User name fields, phone, and address."""
        from app.models.user import User

        self_client = await client_with_overrides(
            {require_self_driver_or_admin: lambda: DriverAccess.SELF}
        )
        with (
            patch("firebase_admin.auth.update_user") as mock_update_user,
            patch("firebase_admin.auth.set_custom_user_claims") as mock_claims,
        ):
            response = await self_client.put(
                f"/drivers/{test_driver.driver_id}",
                json={
                    "first_name": "Updated",
                    "last_name": "Driver",
                    "phone": "+14165550123",
                    "address": "456 New Address St",
                },
            )

        assert response.status_code == 200
        data = response.json()
        assert data["first_name"] == "Updated"
        assert data["last_name"] == "Driver"
        assert data["phone"] == "tel:+1-416-555-0123"
        assert data["address"] == "456 New Address St"

        await test_session.refresh(test_driver)
        user = await test_session.get(User, test_driver.user_id)
        assert user is not None
        assert user.first_name == "Updated"
        assert user.last_name == "Driver"
        assert test_driver.phone == "tel:+1-416-555-0123"
        assert test_driver.address == "456 New Address St"
        mock_update_user.assert_called_once_with(
            user.auth_id,
            display_name="Updated Driver",
        )
        mock_claims.assert_called_once_with(
            user.auth_id,
            {
                "role": user.role,
                "given_name": "Updated",
                "family_name": "Driver",
            },
        )

    @pytest.mark.asyncio
    async def test_self_driver_cannot_update_admin_only_fields(
        self,
        client_with_overrides: Any,
        test_driver: Any,
        test_session: AsyncSession,
    ) -> None:
        """Self-driver update rejects admin-only fields and does not persist them."""
        original_active = test_driver.active
        original_license_plate = test_driver.license_plate
        original_car_make_model = test_driver.car_make_model
        original_partner_driver_name = test_driver.partner_driver_name
        self_client = await client_with_overrides(
            {require_self_driver_or_admin: lambda: DriverAccess.SELF}
        )

        response = await self_client.put(
            f"/drivers/{test_driver.driver_id}",
            json={
                "active": False,
                "license_plate": "NEW-PLATE",
                "car_make_model": "New Car",
                "partner_driver_name": "New Partner",
            },
        )

        assert response.status_code == 403
        await test_session.refresh(test_driver)
        assert test_driver.active is original_active
        assert test_driver.license_plate == original_license_plate
        assert test_driver.car_make_model == original_car_make_model
        assert test_driver.partner_driver_name == original_partner_driver_name

    @pytest.mark.asyncio
    async def test_update_driver_rejects_explicit_null(
        self,
        async_client: AsyncClient,
        test_driver: Any,
        test_session: AsyncSession,
    ) -> None:
        """Explicit null for a non-nullable field is a 422, not a commit-time 500."""
        from app.models.user import User

        user = await test_session.get(User, test_driver.user_id)
        assert user is not None
        original_first_name = user.first_name

        response = await async_client.put(
            f"/drivers/{test_driver.driver_id}",
            json={"first_name": None},
        )

        assert response.status_code == 422
        await test_session.refresh(user)
        assert user.first_name == original_first_name

    @pytest.mark.asyncio
    async def test_admin_updates_driver_name_and_admin_only_fields(
        self,
        async_client: AsyncClient,
        test_driver: Any,
        test_session: AsyncSession,
    ) -> None:
        """Admin update keeps the full DriverUpdate surface, including User names."""
        from app.models.user import User

        with (
            patch("firebase_admin.auth.update_user") as mock_update_user,
            patch("firebase_admin.auth.set_custom_user_claims") as mock_claims,
        ):
            response = await async_client.put(
                f"/drivers/{test_driver.driver_id}",
                json={
                    "first_name": "Admin",
                    "last_name": "Updated",
                    "address": "456 Admin Address St",
                    "active": False,
                },
            )

        assert response.status_code == 200
        data = response.json()
        assert data["first_name"] == "Admin"
        assert data["last_name"] == "Updated"
        assert data["address"] == "456 Admin Address St"
        assert data["active"] is False

        await test_session.refresh(test_driver)
        user = await test_session.get(User, test_driver.user_id)
        assert user is not None
        assert user.first_name == "Admin"
        assert user.last_name == "Updated"
        assert test_driver.address == "456 Admin Address St"
        assert test_driver.active is False
        mock_update_user.assert_called_once_with(
            user.auth_id,
            display_name="Admin Updated",
        )
        mock_claims.assert_called_once_with(
            user.auth_id,
            {
                "role": user.role,
                "given_name": "Admin",
                "family_name": "Updated",
            },
        )

    @pytest.mark.asyncio
    async def test_update_driver_not_found(self, async_client: AsyncClient) -> None:
        """Test PUT /drivers/{driver_id} returns 404 for non-existent driver."""
        fake_id = uuid4()
        update_data = {"address": "456 New Address St"}
        response = await async_client.put(f"/drivers/{fake_id}", json=update_data)
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_driver(
        self, async_client: AsyncClient, test_driver: Any
    ) -> None:
        """DELETE /drivers/{driver_id} removes the driver; their routes are
        detached (driver_id SET NULL) rather than deleted.

        The delete also removes the user row and the Firebase account — see
        tests/test_driver_delete.py for that half of the contract.
        """
        with patch("firebase_admin.auth.delete_user"):
            response = await async_client.delete(f"/drivers/{test_driver.driver_id}")
        assert response.status_code == 204

        get_response = await async_client.get(f"/drivers/{test_driver.driver_id}")
        assert get_response.status_code == 404

    @pytest.mark.asyncio
    async def test_search_driver_by_name(
        self, async_client: AsyncClient, test_driver: Any, test_session: AsyncSession
    ) -> None:
        """GET /drivers searches first and last name server-side."""
        from sqlmodel import select

        from app.models.user import User

        result = await test_session.execute(
            select(User).where(User.user_id == test_driver.user_id)
        )
        user = result.scalar_one()

        response = await async_client.get(f"/drivers/?search={user.first_name}")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert str(data["items"][0]["driver_id"]) == str(test_driver.driver_id)

        response = await async_client.get("/drivers/?search=does-not-exist")
        assert response.status_code == 200
        assert response.json()["items"] == []


class TestLocationRoutes:
    """Test suite for location API routes."""

    @pytest.mark.asyncio
    async def test_get_locations_empty(self, async_client: AsyncClient) -> None:
        """Test GET /locations returns empty paginated response when no locations exist."""
        response = await async_client.get("/locations/")
        assert response.status_code == 200
        data = response.json()
        assert data["items"] == []
        assert data["total"] == 0
        assert data["page"] == 1
        assert data["total_pages"] == 0

    @pytest.mark.asyncio
    async def test_create_location(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Test POST /locations creates a new location."""
        payload = {
            **sample_location_data,
            "location_group_id": str(test_location_group.location_group_id),
        }
        response = await async_client.post("/locations/", json=payload)
        assert response.status_code == 201
        data = response.json()
        assert data["contact_name"] == sample_location_data["contact_name"]
        assert data["address"] == sample_location_data["address"]
        assert "location_id" in data
        assert data["note_chain_id"] is not None  # auto-created

    @pytest.mark.asyncio
    async def test_create_location_accepts_configured_delivery_type(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """POST /locations validates delivery_type against system settings."""
        settings_response = await async_client.patch(
            "/system-settings/",
            json={"delivery_types": ["School", "Family", "Pantry"]},
        )
        assert settings_response.status_code == 200

        response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
                "delivery_type": "Pantry",
            },
        )

        assert response.status_code == 201
        assert response.json()["delivery_type"] == "Pantry"

    @pytest.mark.asyncio
    async def test_create_location_rejects_unknown_delivery_type(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """POST /locations fails fast when delivery_type is not configured."""
        response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
                "delivery_type": "Unknown",
            },
        )

        assert response.status_code == 400
        assert "Unknown delivery_type" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_get_locations_with_data(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Test GET /locations returns paginated list of locations."""
        # Create a location first
        create_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        assert create_response.status_code == 201

        # Get all locations
        response = await async_client.get("/locations/")
        assert response.status_code == 200
        data = response.json()
        assert len(data["items"]) >= 1
        assert data["total"] >= 1

    @pytest.mark.asyncio
    async def test_get_locations_filters_by_delivery_type(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """GET /locations filters school vs family locations by delivery_type."""
        school_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
                "name": "Central Elementary",
                "contact_name": "School Contact",
                "phone_primary": "tel:+1-519-576-1101",
                "delivery_type": "School",
            },
        )
        family_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
                "name": "Family Contact",
                "contact_name": "Family Contact",
                "phone_primary": "tel:+1-519-576-1103",
                "delivery_type": "Family",
            },
        )
        assert school_response.status_code == 201
        assert family_response.status_code == 201

        school_id = school_response.json()["location_id"]
        family_id = family_response.json()["location_id"]

        school_filter = await async_client.get(
            "/locations/", params={"delivery_type": "School"}
        )
        assert school_filter.status_code == 200
        school_ids = {loc["location_id"] for loc in school_filter.json()["items"]}
        assert school_id in school_ids
        assert family_id not in school_ids

        family_filter = await async_client.get(
            "/locations/", params={"delivery_type": "Family"}
        )
        assert family_filter.status_code == 200
        family_ids = {loc["location_id"] for loc in family_filter.json()["items"]}
        assert family_id in family_ids
        assert school_id not in family_ids

    @pytest.mark.asyncio
    async def test_get_locations_search_by_address(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations?search filters (case-insensitive) on address/postal code."""
        maple = Location(
            location_group_id=test_location_group.location_group_id,
            name="Maple Fam",
            contact_name="Maple Fam",
            address="123 Maple Street, Riverview, ON, T0T 0T0",
            phone_primary="tel:+1-519-576-0001",
            delivery_type="Family",
        )
        oak = Location(
            location_group_id=test_location_group.location_group_id,
            name="Oak Fam",
            contact_name="Oak Fam",
            address="9 Oak Avenue, Elmira, ON, N3B 1A1",
            phone_primary="tel:+1-519-576-0002",
            delivery_type="Family",
        )
        test_session.add_all([maple, oak])
        await test_session.commit()
        await test_session.refresh(maple)

        # Match by street name (case-insensitive).
        by_street = await async_client.get("/locations/", params={"search": "maple"})
        assert by_street.status_code == 200
        assert {loc["location_id"] for loc in by_street.json()["items"]} == {
            str(maple.location_id)
        }

        # The address carries the postal code, so a postal fragment matches too.
        by_postal = await async_client.get("/locations/", params={"search": "T0T"})
        assert {loc["location_id"] for loc in by_postal.json()["items"]} == {
            str(maple.location_id)
        }

    @pytest.mark.asyncio
    async def test_get_locations_search_covers_every_shown_column(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations?search spans each searchable column, and only it.

        The Addresses table's search box is one box over many columns, so each
        assertion types what a reader would see in a cell and expects exactly
        the row that shows it.
        """
        from app.models.location_group import LocationGroup

        schools = LocationGroup(name="Schools North", color="#123456", notes="")
        test_session.add(schools)
        await test_session.commit()
        await test_session.refresh(schools)

        target = Location(
            location_group_id=schools.location_group_id,
            name="Riverview Public School",
            contact_name="Nakamura",
            guardian_name="Priya Ramaswamy",
            address="123 Maple Street, Riverview, ON, T0T 0T0",
            phone_primary="tel:+1-519-576-1234",
            dietary_restrictions="peanut allergy",
            delivery_type="School",
        )
        other = Location(
            location_group_id=test_location_group.location_group_id,
            name="Oak Fam",
            contact_name="Okonkwo",
            guardian_name="Sam Delgado",
            address="9 Oak Avenue, Elmira, ON, N3B 1A1",
            phone_primary="tel:+1-519-576-9999",
            dietary_restrictions="halal",
            delivery_type="Family",
        )
        test_session.add_all([target, other])
        await test_session.commit()
        await test_session.refresh(target)

        async def ids_for(term: str) -> set[str]:
            response = await async_client.get("/locations/", params={"search": term})
            assert response.status_code == 200
            return {loc["location_id"] for loc in response.json()["items"]}

        only_target = {str(target.location_id)}
        # Location name, contact name, guardian name, food restrictions, and
        # delivery group — none of which the old address-only search matched.
        assert await ids_for("riverview public") == only_target
        assert await ids_for("nakamura") == only_target
        assert await ids_for("NAKAMURA") == only_target, "search is case-insensitive"
        assert await ids_for("ramaswamy") == only_target
        assert await ids_for("peanut") == only_target
        assert await ids_for("schools north") == only_target
        # The address (and the postal code it carries) still matches.
        assert await ids_for("maple street") == only_target
        assert await ids_for("T0T") == only_target
        # Phones are stored RFC 3966 but typed in any shape, so they match on
        # digits alone — none of these substrings appear literally in the
        # stored "tel:+1-519-576-1234".
        assert await ids_for("(519) 576-1234") == only_target
        assert await ids_for("5195761234") == only_target
        # A shared fragment matches both rows; a fragment of neither matches none.
        assert await ids_for("519576") == {
            str(target.location_id),
            str(other.location_id),
        }
        assert await ids_for("zzz no such thing") == set()
        # A query only counts as a phone if it reads as one, or a stray digit
        # drags in every row. "T0T" would strip to "0" and match every phone
        # containing a zero; "95" is too short to be even an area code, and
        # appears in the target's phone digits but in neither address.
        assert await ids_for("T0T") == only_target, "postal code, not phone"
        assert await ids_for("95") == set(), "too few digits to be a phone"

    @pytest.mark.asyncio
    async def test_get_locations_rejects_unknown_delivery_type_filter(
        self, async_client: AsyncClient
    ) -> None:
        """GET /locations validates delivery_type filters against settings."""
        response = await async_client.get(
            "/locations/", params={"delivery_type": "Unknown"}
        )

        assert response.status_code == 422
        assert "Unknown delivery_type" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_get_locations_filters_by_location_group(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations filters locations by a single location_group_id."""
        other_group = LocationGroup(name="Other Delivery Group", color="#3357FF")
        target_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Target Family",
            contact_name="Target Family",
            address="1 Target St",
            phone_primary="tel:+1-519-576-0004",
            delivery_type="Family",
            in_roster=True,
        )
        other_location = Location(
            location_group_id=other_group.location_group_id,
            name="Other Family",
            contact_name="Other Family",
            address="1 Other St",
            phone_primary="tel:+1-519-576-0006",
            delivery_type="Family",
            in_roster=True,
        )
        test_session.add(other_group)
        test_session.add_all([target_location, other_location])
        await test_session.commit()
        await test_session.refresh(target_location)
        await test_session.refresh(other_location)

        response = await async_client.get(
            "/locations/",
            params={"location_group_id": str(test_location_group.location_group_id)},
        )

        assert response.status_code == 200
        location_ids = {loc["location_id"] for loc in response.json()["items"]}
        assert str(target_location.location_id) in location_ids
        assert str(other_location.location_id) not in location_ids

    @pytest.mark.asyncio
    async def test_get_locations_filters_by_multiple_location_groups(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations accepts repeated location_group_id query params."""
        second_group = LocationGroup(name="Second Delivery Group", color="#33FF57")
        third_group = LocationGroup(name="Third Delivery Group", color="#5733FF")
        first_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="First Group Family",
            contact_name="First Group Family",
            address="1 First St",
            phone_primary="tel:+1-519-576-0004",
            delivery_type="Family",
            in_roster=True,
        )
        second_location = Location(
            location_group_id=second_group.location_group_id,
            name="Second Group Family",
            contact_name="Second Group Family",
            address="1 Second St",
            phone_primary="tel:+1-519-576-0006",
            delivery_type="Family",
            in_roster=True,
        )
        third_location = Location(
            location_group_id=third_group.location_group_id,
            name="Third Group Family",
            contact_name="Third Group Family",
            address="1 Third St",
            phone_primary="tel:+1-519-576-0007",
            delivery_type="Family",
            in_roster=True,
        )
        test_session.add_all([second_group, third_group])
        test_session.add_all([first_location, second_location, third_location])
        await test_session.commit()
        await test_session.refresh(first_location)
        await test_session.refresh(second_location)
        await test_session.refresh(third_location)

        response = await async_client.get(
            "/locations/",
            params=[
                ("location_group_id", str(test_location_group.location_group_id)),
                ("location_group_id", str(second_group.location_group_id)),
            ],
        )

        assert response.status_code == 200
        location_ids = {loc["location_id"] for loc in response.json()["items"]}
        assert str(first_location.location_id) in location_ids
        assert str(second_location.location_id) in location_ids
        assert str(third_location.location_id) not in location_ids

    @pytest.mark.asyncio
    async def test_get_locations_filters_by_status(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations derives status from in_roster + future route usage."""
        scheduled_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Scheduled Family",
            contact_name="Scheduled Family",
            address="1 Scheduled St",
            phone_primary="tel:+1-519-576-0004",
            delivery_type="Family",
            in_roster=True,
        )
        unscheduled_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Unscheduled Family",
            contact_name="Unscheduled Family",
            address="2 Unscheduled St",
            phone_primary="tel:+1-519-576-0006",
            delivery_type="Family",
            in_roster=True,
        )
        inactive_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Inactive Family",
            contact_name="Inactive Family",
            address="3 Inactive St",
            phone_primary="tel:+1-519-576-0007",
            delivery_type="Family",
            in_roster=False,
        )
        archived_scheduled_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Archived Scheduled Family",
            contact_name="Archived Scheduled Family",
            address="4 Archived Scheduled St",
            phone_primary="tel:+1-519-576-4444",
            delivery_type="Family",
            in_roster=False,
        )
        # RouteGroup must exist before Routes (Route.route_group_id is a
        # mandatory FK).
        route_group = RouteGroup(name="Future Route Group", drive_date=date(2099, 1, 1))
        test_session.add(route_group)
        test_session.add_all(
            [
                scheduled_location,
                unscheduled_location,
                inactive_location,
                archived_scheduled_location,
            ]
        )
        await test_session.commit()
        await test_session.refresh(route_group)
        await test_session.refresh(scheduled_location)
        await test_session.refresh(unscheduled_location)
        await test_session.refresh(inactive_location)
        await test_session.refresh(archived_scheduled_location)

        route = Route(
            name="Future Route", length=1.0, route_group_id=route_group.route_group_id
        )
        archived_route = Route(
            name="Future Archived Route",
            length=1.0,
            route_group_id=route_group.route_group_id,
        )
        test_session.add_all([route, archived_route])
        await test_session.commit()
        await test_session.refresh(route)
        await test_session.refresh(archived_route)

        test_session.add_all(
            [
                RouteStop(
                    route_id=route.route_id,
                    location_id=scheduled_location.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=archived_route.route_id,
                    location_id=archived_scheduled_location.location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        active_response = await async_client.get(
            "/locations/", params={"status": "Active"}
        )
        unscheduled_response = await async_client.get(
            "/locations/", params={"status": "Unscheduled"}
        )
        inactive_response = await async_client.get(
            "/locations/", params={"status": "Inactive"}
        )

        assert active_response.status_code == 200
        assert unscheduled_response.status_code == 200
        assert inactive_response.status_code == 200

        active_ids = {loc["location_id"] for loc in active_response.json()["items"]}
        unscheduled_ids = {
            loc["location_id"] for loc in unscheduled_response.json()["items"]
        }
        inactive_ids = {loc["location_id"] for loc in inactive_response.json()["items"]}

        assert str(scheduled_location.location_id) in active_ids
        assert str(archived_scheduled_location.location_id) in active_ids
        assert str(unscheduled_location.location_id) not in active_ids
        assert str(inactive_location.location_id) not in active_ids

        assert str(unscheduled_location.location_id) in unscheduled_ids
        assert str(scheduled_location.location_id) not in unscheduled_ids
        assert str(archived_scheduled_location.location_id) not in unscheduled_ids
        assert str(inactive_location.location_id) not in unscheduled_ids

        assert str(inactive_location.location_id) in inactive_ids
        assert str(scheduled_location.location_id) not in inactive_ids
        assert str(archived_scheduled_location.location_id) not in inactive_ids
        assert str(unscheduled_location.location_id) not in inactive_ids

    @pytest.mark.asyncio
    async def test_get_locations_filters_by_delivery_type_and_status(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations combines delivery type and status filters."""
        active_school_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Central Elementary",
            contact_name="Active School",
            address="1 School St",
            phone_primary="tel:+1-519-576-5555",
            delivery_type="School",
            in_roster=True,
        )
        active_family_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Active Family",
            contact_name="Active Family",
            address="1 Family St",
            phone_primary="tel:+1-519-576-6666",
            delivery_type="Family",
            in_roster=True,
        )
        unscheduled_school_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Unscheduled Elementary",
            contact_name="Unscheduled School",
            address="2 School St",
            phone_primary="tel:+1-519-576-7777",
            delivery_type="School",
            in_roster=True,
        )
        route_group = RouteGroup(
            name="Future Combined Route Group", drive_date=date(2099, 1, 1)
        )
        test_session.add(route_group)
        test_session.add_all(
            [
                active_school_location,
                active_family_location,
                unscheduled_school_location,
            ]
        )
        await test_session.commit()
        await test_session.refresh(route_group)
        await test_session.refresh(active_school_location)
        await test_session.refresh(active_family_location)
        await test_session.refresh(unscheduled_school_location)

        school_route = Route(
            name="Future School Route",
            length=1.0,
            route_group_id=route_group.route_group_id,
        )
        family_route = Route(
            name="Future Family Route",
            length=1.0,
            route_group_id=route_group.route_group_id,
        )
        test_session.add_all([school_route, family_route])
        await test_session.commit()
        await test_session.refresh(school_route)
        await test_session.refresh(family_route)

        test_session.add_all(
            [
                RouteStop(
                    route_id=school_route.route_id,
                    location_id=active_school_location.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=family_route.route_id,
                    location_id=active_family_location.location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get(
            "/locations/", params={"delivery_type": "School", "status": "Active"}
        )

        assert response.status_code == 200
        location_ids = {loc["location_id"] for loc in response.json()["items"]}
        assert str(active_school_location.location_id) in location_ids
        assert str(active_family_location.location_id) not in location_ids
        assert str(unscheduled_school_location.location_id) not in location_ids

    @pytest.mark.asyncio
    async def test_get_locations_filters_by_location_group_delivery_type_and_status(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations composes location_group_id with existing filters."""
        other_group = LocationGroup(name="Composed Other Group", color="#00AAFF")
        matching_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Matching School",
            contact_name="Matching School",
            address="1 Matching St",
            phone_primary="tel:+1-519-576-0004",
            delivery_type="School",
            in_roster=True,
        )
        wrong_type_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Wrong Type Family",
            contact_name="Wrong Type Family",
            address="1 Wrong Type St",
            phone_primary="tel:+1-519-576-0006",
            delivery_type="Family",
            in_roster=True,
        )
        wrong_group_location = Location(
            location_group_id=other_group.location_group_id,
            name="Wrong Group School",
            contact_name="Wrong Group School",
            address="1 Wrong Group St",
            phone_primary="tel:+1-519-576-0007",
            delivery_type="School",
            in_roster=True,
        )
        inactive_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Inactive School",
            contact_name="Inactive School",
            address="1 Inactive St",
            phone_primary="tel:+1-519-576-4444",
            delivery_type="School",
            in_roster=False,
        )
        test_session.add(other_group)
        test_session.add_all(
            [
                matching_location,
                wrong_type_location,
                wrong_group_location,
                inactive_location,
            ]
        )
        await test_session.commit()
        await test_session.refresh(matching_location)
        await test_session.refresh(wrong_type_location)
        await test_session.refresh(wrong_group_location)
        await test_session.refresh(inactive_location)

        response = await async_client.get(
            "/locations/",
            params={
                "location_group_id": str(test_location_group.location_group_id),
                "delivery_type": "School",
                "status": "Unscheduled",
            },
        )

        assert response.status_code == 200
        location_ids = {loc["location_id"] for loc in response.json()["items"]}
        assert str(matching_location.location_id) in location_ids
        assert str(wrong_type_location.location_id) not in location_ids
        assert str(wrong_group_location.location_id) not in location_ids
        assert str(inactive_location.location_id) not in location_ids

    @pytest.mark.asyncio
    async def test_get_locations_location_group_filter_preserves_pagination(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations paginates after filtering by location_group_id."""
        other_group = LocationGroup(name="Pagination Other Group", color="#AA00FF")
        target_locations = [
            Location(
                location_group_id=test_location_group.location_group_id,
                name=f"Paged Family {index}",
                contact_name=f"Paged Family {index}",
                address=f"{index} Paged St",
                phone_primary=f"tel:+1-519-576-111{index}",
                delivery_type="Family",
                in_roster=True,
            )
            for index in range(3)
        ]
        other_location = Location(
            location_group_id=other_group.location_group_id,
            name="Excluded Paged Family",
            contact_name="Excluded Paged Family",
            address="1 Excluded Paged St",
            phone_primary="tel:+1-519-576-0006",
            delivery_type="Family",
            in_roster=True,
        )
        test_session.add(other_group)
        test_session.add_all([*target_locations, other_location])
        await test_session.commit()

        response = await async_client.get(
            "/locations/",
            params={
                "location_group_id": str(test_location_group.location_group_id),
                "page": 1,
                "page_size": 2,
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["items"]) == 2
        assert data["total"] == 3
        assert data["page"] == 1
        assert data["page_size"] == 2
        assert data["total_pages"] == 2
        assert {item["location_group_id"] for item in data["items"]} == {
            str(test_location_group.location_group_id)
        }

    @pytest.mark.asyncio
    async def test_get_location_by_id(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Test GET /locations/{location_id} returns specific location."""
        # Create a location first
        create_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        location_id = create_response.json()["location_id"]

        # Get the location by ID
        response = await async_client.get(f"/locations/{location_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["location_id"] == location_id
        assert data["contact_name"] == sample_location_data["contact_name"]

    @pytest.mark.asyncio
    async def test_get_location_not_found(self, async_client: AsyncClient) -> None:
        """Test GET /locations/{location_id} returns 404 for non-existent location."""
        fake_id = uuid4()
        response = await async_client.get(f"/locations/{fake_id}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("address", "expected_detail"),
        [
            ("99999 Imprecise Pkwy", "not specific enough"),
            ("Invalid Address", "Geocoding failed"),
        ],
        ids=["imprecise centroid match", "no result at all"],
    )
    async def test_create_location_rejects_undeliverable_address(
        self,
        client_with_overrides: Any,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
        address: str,
        expected_detail: str,
    ) -> None:
        """An address we can't route to is the caller's input, so 400 + reason.

        It used to escape as a bare ValueError and surface as a 500 with no
        indication of what was wrong with the address.
        """
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )

        payload = {
            **sample_location_data,
            "location_group_id": str(test_location_group.location_group_id),
            "address": address,
        }
        # Without coordinates in the payload, create geocodes the address.
        del payload["latitude"]
        del payload["longitude"]

        response = await async_client.post("/locations/", json=payload)

        assert response.status_code == 400
        assert expected_detail in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_apply_import_rejects_unknown_delivery_type(
        self, async_client: AsyncClient
    ) -> None:
        """POST /locations/import validates delivery_type against settings."""
        response = await async_client.post(
            "/locations/import",
            **import_review_request([], delivery_type="Unknown"),
        )

        assert response.status_code == 400
        assert "Unknown delivery_type" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_delete_location(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Test DELETE /locations/{location_id} deletes a location."""
        # Create a location first
        create_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        location_id = create_response.json()["location_id"]

        # Delete the location
        response = await async_client.delete(f"/locations/{location_id}")
        assert response.status_code == 204

        # Verify deletion
        get_response = await async_client.get(f"/locations/{location_id}")
        assert get_response.status_code == 404

    @pytest.mark.asyncio
    async def test_get_locations_includes_group_name(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """GET /locations (list + single) exposes location_group_name. Both
        paths must eager-load location_group, else reading the name lazy-loads
        and 500s on the async session."""
        create_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        assert create_response.status_code == 201
        location_id = create_response.json()["location_id"]

        listing = await async_client.get("/locations/")
        item = next(
            i for i in listing.json()["items"] if i["location_id"] == location_id
        )
        assert item["location_group_name"] == test_location_group.name

        single = await async_client.get(f"/locations/{location_id}")
        assert single.status_code == 200
        assert single.json()["location_group_name"] == test_location_group.name

    @pytest.mark.asyncio
    async def test_delete_all_locations(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """DELETE /locations removes every location (bulk destructive)."""
        for i in range(2):
            resp = await async_client.post(
                "/locations/",
                json={
                    **sample_location_data,
                    "contact_name": f"Contact {i}",
                    "location_group_id": str(test_location_group.location_group_id),
                },
            )
            assert resp.status_code == 201

        delete_response = await async_client.delete("/locations/")
        assert delete_response.status_code == 204

        listing = await async_client.get("/locations/")
        assert listing.json()["items"] == []
        assert listing.json()["total"] == 0

    @pytest.mark.asyncio
    async def test_get_locations_returns_aggregate_fields(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """GET /locations includes assigned_route, last_delivery_date, total_deliveries."""
        create_resp = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        assert create_resp.status_code == 201

        response = await async_client.get("/locations/")
        assert response.status_code == 200
        loc = response.json()["items"][0]
        assert loc["assigned_route"] is None
        assert loc["last_delivery_date"] is None
        assert loc["total_deliveries"] == 0
        assert loc["latest_note"] is None

    @pytest.mark.asyncio
    async def test_get_locations_surfaces_latest_non_system_note(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /locations returns the most recent non-system note as latest_note."""
        from app.models.note import Note

        chain = NoteChain(
            read_permission=NotePermission.ALL, write_permission=NotePermission.ALL
        )
        test_session.add(chain)
        await test_session.flush()

        location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Noted Family",
            contact_name="Noted Family",
            address="7 Note St",
            phone_primary="tel:+1-519-576-0000",
            delivery_type="Family",
            note_chain_id=chain.note_chain_id,
        )
        # An older human note, a newer human note, and a still-newer system
        # note: the preview should be the newest *non-system* message.
        test_session.add_all(
            [
                location,
                Note(
                    note_chain_id=chain.note_chain_id,
                    message="Old note",
                    is_system=False,
                    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                ),
                Note(
                    note_chain_id=chain.note_chain_id,
                    message="Gate code 2736",
                    is_system=False,
                    created_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
                    updated_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
                ),
                Note(
                    note_chain_id=chain.note_chain_id,
                    message="System event",
                    is_system=True,
                    created_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
                    updated_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get("/locations/")
        assert response.status_code == 200
        loc = next(
            item
            for item in response.json()["items"]
            if item["location_id"] == str(location.location_id)
        )
        assert loc["latest_note"] == "Gate code 2736"

    @pytest.mark.asyncio
    async def test_get_location_by_id_returns_aggregate_fields(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """GET /locations/{id} includes assigned_route, last_delivery_date, total_deliveries."""
        create_resp = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        assert create_resp.status_code == 201
        loc_id = create_resp.json()["location_id"]

        response = await async_client.get(f"/locations/{loc_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["assigned_route"] is None
        assert data["last_delivery_date"] is None
        assert data["total_deliveries"] == 0

    @pytest.mark.asyncio
    async def test_location_aggregates_with_completed_delivery(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """Completed delivery (RouteStopSnapshot exists) populates total_deliveries and last_delivery_date."""
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Delivered Family",
            contact_name="Delivered Family",
            address="10 Delivered St",
            phone_primary="tel:+1-519-576-0011",
            delivery_type="Family",
            in_roster=True,
        )
        past_group = RouteGroup(name="Past Route Group", drive_date=date(2024, 6, 1))
        test_session.add_all([loc, past_group])
        await test_session.commit()
        await test_session.refresh(loc)
        await test_session.refresh(past_group)

        route = Route(
            name="Past Route", length=1.0, route_group_id=past_group.route_group_id
        )
        test_session.add(route)
        await test_session.commit()
        await test_session.refresh(route)

        stop = RouteStop(
            route_id=route.route_id,
            location_id=loc.location_id,
            stop_number=1,
        )
        test_session.add(stop)
        await test_session.commit()
        await test_session.refresh(stop)

        snapshot = RouteStopSnapshot(
            route_stop_id=stop.route_stop_id,
            address="10 Delivered St",
            contact_name="Delivered Family",
            phone_primary="tel:+1-519-576-0011",
            num_children=2,
            latitude=0.0,
            longitude=0.0,
        )
        test_session.add(snapshot)
        await test_session.commit()

        response = await async_client.get(f"/locations/{loc.location_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["total_deliveries"] == 1
        assert data["last_delivery_date"] is not None
        assert data["last_delivery_date"].startswith("2024-06-01")
        assert data["assigned_route"] is None

    @pytest.mark.asyncio
    async def test_location_aggregates_with_assigned_route(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """Upcoming route (no snapshot) populates assigned_route but not delivery aggregates."""
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Upcoming Family",
            contact_name="Upcoming Family",
            address="20 Upcoming St",
            phone_primary="tel:+1-519-576-0010",
            delivery_type="Family",
            in_roster=True,
        )
        future_group = RouteGroup(
            name="Future Route Group", drive_date=date(2099, 7, 1)
        )
        test_session.add_all([loc, future_group])
        await test_session.commit()
        await test_session.refresh(loc)
        await test_session.refresh(future_group)

        route = Route(
            name="Future Route Alpha",
            length=1.0,
            route_group_id=future_group.route_group_id,
        )
        test_session.add(route)
        await test_session.commit()
        await test_session.refresh(route)

        test_session.add(
            RouteStop(
                route_id=route.route_id,
                location_id=loc.location_id,
                stop_number=1,
            )
        )
        await test_session.commit()

        response = await async_client.get(f"/locations/{loc.location_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["assigned_route"] == "Future Route Alpha"
        assert data["total_deliveries"] == 0
        assert data["last_delivery_date"] is None

    @pytest.mark.asyncio
    async def test_location_assigned_route_picks_soonest(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """When a location is on multiple upcoming routes, assigned_route is the soonest."""
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Multi Route Family",
            contact_name="Multi Route Family",
            address="30 Multi St",
            phone_primary="tel:+1-519-576-7777",
            delivery_type="Family",
            in_roster=True,
        )
        sooner_group = RouteGroup(name="Sooner Group", drive_date=date(2098, 1, 1))
        later_group = RouteGroup(name="Later Group", drive_date=date(2099, 1, 1))
        test_session.add_all([loc, sooner_group, later_group])
        await test_session.commit()
        await test_session.refresh(loc)
        await test_session.refresh(sooner_group)
        await test_session.refresh(later_group)

        sooner_route = Route(
            name="Sooner Route",
            length=1.0,
            route_group_id=sooner_group.route_group_id,
        )
        later_route = Route(
            name="Later Route",
            length=1.0,
            route_group_id=later_group.route_group_id,
        )
        test_session.add_all([sooner_route, later_route])
        await test_session.commit()
        await test_session.refresh(sooner_route)
        await test_session.refresh(later_route)

        test_session.add_all(
            [
                RouteStop(
                    route_id=sooner_route.route_id,
                    location_id=loc.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=later_route.route_id,
                    location_id=loc.location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get(f"/locations/{loc.location_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["assigned_route"] == "Sooner Route"

    @pytest.mark.asyncio
    async def test_location_assigned_route_breaks_same_day_tie_numerically(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """Two routes the same day: the lower-numbered one wins, not the one a
        text sort would put first ("Route 10" < "Route 2" as strings)."""
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Same Day Family",
            contact_name="Same Day Family",
            address="40 SameDay St",
            phone_primary="tel:+1-519-576-8888",
            delivery_type="Family",
            in_roster=True,
        )
        group = RouteGroup(name="Same Day Group", drive_date=date(2098, 6, 1))
        test_session.add_all([loc, group])
        await test_session.commit()
        await test_session.refresh(loc)
        await test_session.refresh(group)

        # Inserted high-first so an unordered query would surface "Route 10".
        route_ten = Route(
            name="Route 10", length=1.0, route_group_id=group.route_group_id
        )
        route_two = Route(
            name="Route 2", length=1.0, route_group_id=group.route_group_id
        )
        test_session.add_all([route_ten, route_two])
        await test_session.commit()
        await test_session.refresh(route_ten)
        await test_session.refresh(route_two)

        test_session.add_all(
            [
                RouteStop(
                    route_id=route_ten.route_id,
                    location_id=loc.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=route_two.route_id,
                    location_id=loc.location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get(f"/locations/{loc.location_id}")
        assert response.status_code == 200
        assert response.json()["assigned_route"] == "Route 2"

        # The list endpoint reads through the same loader.
        listed = await async_client.get("/locations/")
        assert listed.status_code == 200
        row = next(
            item
            for item in listed.json()["items"]
            if item["location_id"] == str(loc.location_id)
        )
        assert row["assigned_route"] == "Route 2"

    @pytest.mark.asyncio
    async def test_get_locations_sort_by_status_spans_pages(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """sort_by applies before pagination, so page 1 holds the first row overall."""
        # Created in this order so the default newest-first order is the
        # reverse of the status order.
        inactive = Location(
            location_group_id=test_location_group.location_group_id,
            name="Inactive",
            contact_name="Inactive",
            address="1 Inactive St",
            phone_primary="tel:+1-519-576-0001",
            num_children=1,
            delivery_type="Family",
            in_roster=False,
        )
        test_session.add(inactive)
        await test_session.commit()
        unscheduled = Location(
            location_group_id=test_location_group.location_group_id,
            name="Unscheduled",
            contact_name="Unscheduled",
            address="2 Unscheduled St",
            phone_primary="tel:+1-519-576-0002",
            num_children=1,
            delivery_type="Family",
        )
        test_session.add(unscheduled)
        await test_session.commit()
        active = Location(
            location_group_id=test_location_group.location_group_id,
            name="Active",
            contact_name="Active",
            address="3 Active St",
            phone_primary="tel:+1-519-576-0003",
            num_children=1,
            delivery_type="Family",
        )
        test_session.add(active)
        group = RouteGroup(name="Future", drive_date=date(2099, 1, 1))
        test_session.add(group)
        await test_session.flush()
        route = Route(name="R", length=1.0, route_group_id=group.route_group_id)
        test_session.add(route)
        await test_session.flush()
        test_session.add(
            RouteStop(
                route_id=route.route_id,
                location_id=active.location_id,
                stop_number=1,
            )
        )
        await test_session.commit()

        async def statuses(order: str) -> list[str]:
            pages = [
                await async_client.get(
                    "/locations/",
                    params={
                        "sort_by": "status",
                        "order": order,
                        "page": n,
                        "page_size": 1,
                    },
                )
                for n in (1, 2, 3)
            ]
            return [p.json()["items"][0]["status"] for p in pages]

        assert await statuses("asc") == ["Active", "Inactive", "Unscheduled"]
        assert await statuses("desc") == ["Unscheduled", "Inactive", "Active"]

    @pytest.mark.asyncio
    async def test_get_locations_sort_by_last_delivery_puts_never_delivered_last(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """Last delivery counts completed (snapshotted) stops only; locations
        never delivered to sort last both ways."""
        locs = [
            Location(
                location_group_id=test_location_group.location_group_id,
                name=name,
                contact_name=name,
                address=f"{i} {name} St",
                phone_primary=f"tel:+1-519-576-000{i}",
                num_children=1,
                delivery_type="Family",
            )
            for i, name in enumerate(["Early", "Never", "Late"], start=1)
        ]
        test_session.add_all(locs)
        await test_session.flush()
        for loc, day in ((locs[0], 1), (locs[2], 5)):
            group = RouteGroup(name=f"G{day}", drive_date=date(2020, 1, day))
            test_session.add(group)
            await test_session.flush()
            route = Route(name="R", length=1.0, route_group_id=group.route_group_id)
            test_session.add(route)
            await test_session.flush()
            stop = RouteStop(
                route_id=route.route_id, location_id=loc.location_id, stop_number=1
            )
            test_session.add(stop)
            await test_session.flush()
            test_session.add(
                RouteStopSnapshot(
                    route_stop_id=stop.route_stop_id,
                    address=loc.address,
                    contact_name=loc.contact_name,
                    phone_primary=loc.phone_primary,
                    num_children=loc.num_children,
                    latitude=43.0,
                    longitude=-80.0,
                )
            )
        await test_session.commit()

        async def names(order: str) -> list[str]:
            res = await async_client.get(
                "/locations/", params={"sort_by": "last_delivery", "order": order}
            )
            assert res.status_code == 200
            return [r["contact_name"] for r in res.json()["items"]]

        assert await names("asc") == ["Early", "Late", "Never"]
        assert await names("desc") == ["Late", "Early", "Never"]

    @pytest.mark.asyncio
    async def test_get_locations_rejects_unknown_sort_by(
        self, async_client: AsyncClient
    ) -> None:
        res = await async_client.get("/locations/", params={"sort_by": "address"})
        assert res.status_code == 422


class TestLocationImportRoutes:
    """Test suite for location import validation, review, and ingest."""

    @pytest.mark.asyncio
    async def test_review_locations_rejects_unknown_delivery_type(
        self, async_client: AsyncClient
    ) -> None:
        request = import_review_request([], delivery_type="Unknown")

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 400
        assert "Unknown delivery_type" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_review_locations_emits_specific_blocking_alerts(
        self, client_with_overrides: Any
    ) -> None:
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        request = import_review_request(
            [
                {"Name": "", "Address": "", "Delivery Group": "", "Phone": ""},
                {
                    "Name": "12345",
                    "Address": "1 Valid St",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164168",
                },
                {
                    "Name": "Invalid Address Family",
                    "Address": "Invalid Address",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164169",
                },
                {
                    "Name": "Invalid Phone Family",
                    "Address": "2 Valid St",
                    "Delivery Group": "Monday",
                    "Phone": "not-a-phone",
                },
                {
                    "Name": "Invalid Secondary Phone Family",
                    "Address": "3 Valid St",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164170",
                    "Secondary Phone": "not-a-phone",
                },
            ]
        )

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert set(body["rows"][0]["alerts"]) == {
            "MISSING_NAME",
            "MISSING_ADDRESS",
            "MISSING_DELIVERY_GROUP",
            "MISSING_PHONE_NUMBER",
        }
        assert body["rows"][1]["alerts"] == ["INVALID_NAME"]
        assert body["rows"][2]["alerts"] == ["INVALID_ADDRESS"]
        assert body["rows"][3]["alerts"] == ["INVALID_PHONE_NUMBER"]
        assert body["rows"][4]["alerts"] == ["INVALID_SECONDARY_PHONE_NUMBER"]
        assert fake_maps.calls == [
            "1 Valid St",
            "Invalid Address",
            "2 Valid St",
            "3 Valid St",
        ]

    @pytest.mark.asyncio
    async def test_review_locations_rejects_imprecise_geocode(
        self, client_with_overrides: Any
    ) -> None:
        """An address Google resolves to a town centroid is not deliverable.

        Google answers a nonexistent street with the surrounding township, which
        arrives as an ordinary successful result. Those rows must raise
        INVALID_ADDRESS rather than importing as a stop in the middle of nowhere.
        """
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        request = import_review_request(
            [
                {
                    "Name": "Precise Family",
                    "Address": "1 Valid St",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164168",
                },
                {
                    "Name": "Centroid Family",
                    "Address": "99999 Imprecise Pkwy",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164169",
                },
            ]
        )

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert body["rows"][0]["alerts"] == []
        assert body["rows"][1]["alerts"] == ["INVALID_ADDRESS"]
        # The imprecise row keeps the address the admin typed, so the review
        # screen doesn't imply we accepted Google's fallback match.
        assert body["rows"][1]["location"]["address"] == "99999 Imprecise Pkwy"

    @pytest.mark.asyncio
    async def test_apply_import_refuses_imprecise_address(
        self, client_with_overrides: Any
    ) -> None:
        """Applying is blocked too, not just flagged in the preview."""
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        request = import_review_request(
            [
                {
                    "Name": "Centroid Family",
                    "Address": "99999 Imprecise Pkwy",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164169",
                },
            ]
        )

        response = await async_client.post("/locations/import", **request)

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_review_locations_detects_duplicate_groups_by_two_of_three(
        self, client_with_overrides: Any
    ) -> None:
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        request = import_review_request(
            [
                {
                    "Name": "Same Name Address",
                    "Address": "10 Match St",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164168",
                },
                {
                    "Name": "Same Name Address",
                    "Address": "10 Match St",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164169",
                },
                {
                    "Name": "Same Name Phone",
                    "Address": "11 Match St",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164170",
                },
                {
                    "Name": "Same Name Phone",
                    "Address": "12 Changed St",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164170",
                },
                {
                    "Name": "Same Address Phone A",
                    "Address": "13 Match St",
                    "Delivery Group": "Monday",
                    "Phone": "+14165550100",
                },
                {
                    "Name": "Same Address Phone B",
                    "Address": "13 Match St",
                    "Delivery Group": "Monday",
                    "Phone": "+14165550100",
                },
                {
                    "Name": "Exact Duplicate",
                    "Address": "14 Match St",
                    "Delivery Group": "Monday",
                    "Phone": "+15195550123",
                },
                {
                    "Name": "Exact Duplicate",
                    "Address": "14 Match St",
                    "Delivery Group": "Monday",
                    "Phone": "+15195550123",
                },
                {
                    "Name": "Apartment A",
                    "Address": "15 Shared Building",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164171",
                },
                {
                    "Name": "Apartment B",
                    "Address": "15 Shared Building",
                    "Delivery Group": "Monday",
                    "Phone": "+14164164172",
                },
            ]
        )

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert body["duplicate_groups"] == [
            {"rows": [1, 2], "matching_fields": ["address", "contact_name"]},
            {"rows": [3, 4], "matching_fields": ["contact_name", "phone_primary"]},
            {"rows": [5, 6], "matching_fields": ["address", "phone_primary"]},
            {
                "rows": [7, 8],
                "matching_fields": ["address", "contact_name", "phone_primary"],
            },
        ]
        duplicate_rows = {
            row["row"] for row in body["rows"] if "LOCAL_DUPLICATE" in row["alerts"]
        }
        assert duplicate_rows == {1, 2, 3, 4, 5, 6, 7, 8}
        assert body["rows"][8]["alerts"] == []
        assert body["rows"][9]["alerts"] == []

    @pytest.mark.asyncio
    async def test_review_locations_classifies_import_rows_with_two_of_three_matching(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        stale_group = LocationGroup(name="Stale Group", color="#222222", notes="")
        test_session.add(stale_group)
        test_session.add_all(
            [
                Location(
                    location_group_id=test_location_group.location_group_id,
                    name="Exact Family",
                    contact_name="Exact Family",
                    address="Formatted 1 Main St",
                    phone_primary="+14164164168",
                    num_children=1,
                    delivery_type="Family",
                ),
                Location(
                    location_group_id=test_location_group.location_group_id,
                    name="Address Change Family",
                    contact_name="Address Change Family",
                    address="Formatted Old Address",
                    phone_primary="+14164164169",
                    num_children=2,
                    delivery_type="Family",
                ),
                Location(
                    location_group_id=test_location_group.location_group_id,
                    name="Phone Change Family",
                    contact_name="Phone Change Family",
                    address="Formatted 3 Main St",
                    phone_primary="+14164164170",
                    num_children=3,
                    delivery_type="Family",
                ),
                Location(
                    location_group_id=stale_group.location_group_id,
                    name="Stale Family",
                    contact_name="Stale Family",
                    address="Formatted 9 Main St",
                    phone_primary="+14165550100",
                    num_children=4,
                    delivery_type="Family",
                ),
            ]
        )
        await test_session.commit()

        request = import_review_request(
            [
                {
                    "Name": "Exact Family",
                    "Address": "1 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164168",
                    "Children": "1",
                },
                {
                    "Name": "Address Change Family",
                    "Address": "New Address",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164169",
                    "Children": "2",
                },
                {
                    "Name": "Phone Change Family",
                    "Address": "3 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+15195550123",
                    "Children": "3",
                },
                {
                    "Name": "Net New Family",
                    "Address": "4 Main St",
                    "Delivery Group": "New Group",
                    "Phone": "+14164164171",
                    "Children": "5",
                },
            ]
        )

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert [entry["contact_name"] for entry in body["net_new"]] == [
            "Net New Family"
        ]
        assert [entry["contact_name"] for entry in body["stale"]] == ["Stale Family"]
        # Carried off the existing Location, not the import — the review step
        # shows what is being taken off the roster.
        assert body["stale"][0]["num_children"] == 4
        changed_by_name = {entry["contact_name"]: entry for entry in body["changed"]}
        assert set(changed_by_name) == {
            "Address Change Family",
            "Phone Change Family",
        }
        assert changed_by_name["Address Change Family"]["address"] == {
            "new_value": "Formatted New Address",
            "old_value": "Formatted Old Address",
        }
        assert changed_by_name["Phone Change Family"]["phone_primary"] == {
            "new_value": "tel:+1-519-555-0123",
            "old_value": "tel:+1-416-416-4170",
        }

    @pytest.mark.asyncio
    async def test_review_and_ingest_scope_stale_and_matches_to_delivery_type(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        family_match = Location(
            location_group_id=test_location_group.location_group_id,
            name="Shared Name",
            contact_name="Shared Name",
            address="Formatted 11 Main St",
            phone_primary="+14164164168",
            num_children=2,
            delivery_type="Family",
        )
        school_same_identity = Location(
            location_group_id=test_location_group.location_group_id,
            name="Shared Name",
            contact_name="Shared Name",
            address="Formatted 11 Main St",
            phone_primary="+14164164168",
            num_children=2,
            delivery_type="School",
        )
        stale_family = Location(
            location_group_id=test_location_group.location_group_id,
            name="Stale Family",
            contact_name="Stale Family",
            address="Formatted 12 Main St",
            phone_primary="+14164164169",
            num_children=1,
            delivery_type="Family",
        )
        untouched_school = Location(
            location_group_id=test_location_group.location_group_id,
            name="Untouched School",
            contact_name="Untouched School",
            address="Formatted 13 Main St",
            phone_primary="+14164164170",
            num_children=1,
            delivery_type="School",
        )
        test_session.add_all(
            [family_match, school_same_identity, stale_family, untouched_school]
        )
        await test_session.commit()

        review_request = import_review_request(
            [
                {
                    "Name": "Shared Name",
                    "Address": "11 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+15195550123",
                    "Children": "2",
                }
            ],
            delivery_type="Family",
        )

        review_response = await async_client.post(
            "/locations/import/preview", **review_request
        )

        assert review_response.status_code == 200
        review_body = review_response.json()
        assert review_body["success"] is True
        assert review_body["net_new"] == []
        assert [entry["location_id"] for entry in review_body["stale"]] == [
            str(stale_family.location_id)
        ]
        assert [entry["location_id"] for entry in review_body["changed"]] == [
            str(family_match.location_id)
        ]

        ingest_response = await async_client.post("/locations/import", **review_request)

        assert ingest_response.status_code == 200
        await test_session.refresh(family_match)
        await test_session.refresh(school_same_identity)
        await test_session.refresh(stale_family)
        await test_session.refresh(untouched_school)
        assert family_match.in_roster is True
        assert family_match.phone_primary == "tel:+1-519-555-0123"
        assert school_same_identity.in_roster is True
        assert school_same_identity.phone_primary == "tel:+1-416-416-4168"
        assert stale_family.in_roster is False
        assert untouched_school.in_roster is True

    @pytest.mark.asyncio
    async def test_guardian_name_round_trips_through_review_and_ingest(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """A Family row carries a guardian distinct from its School / Last Name.

        Covers all three write paths: a net-new row, a row whose guardian
        changed in place, and a row whose address changed (which replaces the
        Location rather than updating it).
        """
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        renamed_guardian = Location(
            location_group_id=test_location_group.location_group_id,
            name="Nguyen",
            contact_name="Nguyen",
            guardian_name="Old Guardian",
            address="Formatted 30 Main St",
            phone_primary="+14164164180",
            num_children=2,
            delivery_type="Family",
        )
        moved_house = Location(
            location_group_id=test_location_group.location_group_id,
            name="Okafor",
            contact_name="Okafor",
            guardian_name="Stale Guardian",
            address="Formatted 31 Main St",
            phone_primary="+14164164181",
            num_children=1,
            delivery_type="Family",
        )
        test_session.add_all([renamed_guardian, moved_house])
        await test_session.commit()

        request = import_review_request(
            [
                {
                    "Name": "Nguyen",
                    "Guardian": "New Guardian",
                    "Address": "30 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164180",
                    "Children": "2",
                },
                {
                    "Name": "Okafor",
                    "Guardian": "Moved Guardian",
                    "Address": "99 Elsewhere Rd",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164181",
                    "Children": "1",
                },
                {
                    "Name": "Brand New",
                    "Guardian": "Fresh Guardian",
                    "Address": "32 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164182",
                    "Children": "3",
                },
            ]
        )

        review = await async_client.post("/locations/import/preview", **request)
        assert review.status_code == 200
        review_body = review.json()
        assert review_body["success"] is True

        # Net-new carries the guardian straight through.
        assert [entry["guardian_name"] for entry in review_body["net_new"]] == [
            "Fresh Guardian"
        ]

        # A guardian-only edit is diffed, so the row surfaces for review at all.
        changed_by_name = {
            entry["contact_name"]: entry for entry in review_body["changed"]
        }
        assert changed_by_name["Nguyen"]["guardian_name"] == {
            "new_value": "New Guardian",
            "old_value": "Old Guardian",
        }
        assert changed_by_name["Okafor"]["guardian_name"] == {
            "new_value": "Moved Guardian",
            "old_value": "Stale Guardian",
        }

        ingest = await async_client.post("/locations/import", **request)
        assert ingest.status_code == 200
        created = {row["contact_name"]: row for row in ingest.json()["created"]}

        # Updated in place — the address did not move.
        await test_session.refresh(renamed_guardian)
        assert renamed_guardian.guardian_name == "New Guardian"

        # Replaced — the address moved, so the guardian lands on the new row
        # and the old one goes off the roster.
        await test_session.refresh(moved_house)
        assert moved_house.in_roster is False
        assert created["Okafor"]["guardian_name"] == "Moved Guardian"
        assert created["Brand New"]["guardian_name"] == "Fresh Guardian"

    @pytest.mark.asyncio
    async def test_review_locations_blank_children_does_not_mark_changed(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        test_session.add(
            Location(
                location_group_id=test_location_group.location_group_id,
                name="Blank Children Family",
                contact_name="Blank Children Family",
                address="Formatted 22 Main St",
                phone_primary="+14164164168",
                num_children=7,
                delivery_type="Family",
            )
        )
        await test_session.commit()

        request = import_review_request(
            [
                {
                    "Name": "Blank Children Family",
                    "Address": "22 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164168",
                    "Children": "",
                }
            ]
        )

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["changed"] == []
        assert body["net_new"] == []
        assert body["stale"] == []

    @pytest.mark.asyncio
    async def test_review_and_ingest_apply_halal_and_dietary_restrictions(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """A row whose only edit is halal/restrictions must surface and apply.

        Both fields are written by the import, so they have to take part in
        change detection (or the row is never offered for review) and in the
        applier (or the reviewed change is dropped on ingest).
        """
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Halal Family",
            contact_name="Halal Family",
            address="Formatted 77 Main St",
            phone_primary="+14164164171",
            num_children=3,
            halal=False,
            dietary_restrictions="Peanut",
            delivery_type="Family",
        )
        test_session.add(location)
        await test_session.commit()
        location_id = location.location_id

        rows = [
            {
                "Name": "Halal Family",
                "Address": "77 Main St",
                "Delivery Group": test_location_group.name,
                "Phone": "+14164164171",
                "Children": "3",
                "Halal": "Yes",
                "Food Restrictions": "Dairy",
            }
        ]

        response = await async_client.post(
            "/locations/import/preview", **import_review_request(rows)
        )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert len(body["changed"]) == 1
        changed = body["changed"][0]
        assert changed["halal"] == {"new_value": True, "old_value": False}
        assert changed["dietary_restrictions"] == {
            "new_value": "Dairy",
            "old_value": "Peanut",
        }
        # Untouched fields stay plain values, not old/new pairs.
        assert changed["num_children"] == 3

        response = await async_client.post(
            "/locations/import", **import_review_request(rows)
        )
        assert response.status_code == 200

        await test_session.refresh(location)
        assert location.location_id == location_id
        assert location.halal is True
        assert location.dietary_restrictions == "Dairy"

    @pytest.mark.asyncio
    async def test_ingest_blank_optional_cells_leave_stored_values(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """A blank cell carries no information and must not clear the field.

        A blank cell and an unmapped column both parse to None, so None cannot
        mean "clear this" — the stored value has to survive the import.
        """
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Blank Optionals Family",
            contact_name="Blank Optionals Family",
            address="Formatted 88 Main St",
            phone_primary="+14164164172",
            num_children=5,
            halal=True,
            dietary_restrictions="Gluten",
            in_roster=False,
            delivery_type="Family",
        )
        test_session.add(location)
        await test_session.commit()

        # in_roster=False makes this a changed row even though every mapped
        # field matches, so the applier actually runs over it.
        rows = [
            {
                "Name": "Blank Optionals Family",
                "Address": "88 Main St",
                "Delivery Group": test_location_group.name,
                "Phone": "+14164164172",
                "Children": "",
                "Halal": "",
                "Food Restrictions": "",
            }
        ]

        response = await async_client.post(
            "/locations/import/preview", **import_review_request(rows)
        )
        assert response.status_code == 200
        changed = response.json()["changed"]
        assert len(changed) == 1
        assert changed[0]["num_children"] == 5
        assert changed[0]["halal"] is True
        assert changed[0]["dietary_restrictions"] == "Gluten"

        response = await async_client.post(
            "/locations/import", **import_review_request(rows)
        )
        assert response.status_code == 200

        await test_session.refresh(location)
        assert location.num_children == 5
        assert location.halal is True
        assert location.dietary_restrictions == "Gluten"
        assert location.in_roster is True

    @pytest.mark.asyncio
    async def test_ingest_carries_optional_fields_through_an_address_change(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """A moved location keeps the import's values, not the old row's.

        The move retires the old Location and builds a fresh one, which used to
        copy halal/restrictions off the row being retired — silently discarding
        the edit the admin had just reviewed.
        """
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        test_session.add(
            Location(
                location_group_id=test_location_group.location_group_id,
                name="Moving Family",
                contact_name="Moving Family",
                address="Formatted 99 Old St",
                phone_primary="+14164164173",
                num_children=2,
                halal=False,
                dietary_restrictions="Peanut",
                delivery_type="Family",
            )
        )
        await test_session.commit()

        rows = [
            {
                "Name": "Moving Family",
                "Address": "100 New St",
                "Delivery Group": test_location_group.name,
                "Phone": "+14164164173",
                "Children": "2",
                "Halal": "Yes",
                "Food Restrictions": "Dairy",
            }
        ]

        response = await async_client.post(
            "/locations/import", **import_review_request(rows)
        )

        assert response.status_code == 200
        created = response.json()["created"]
        assert len(created) == 1
        assert created[0]["address"] == "Formatted 100 New St"
        assert created[0]["halal"] is True
        assert created[0]["dietary_restrictions"] == "Dairy"

    @pytest.mark.asyncio
    async def test_review_locations_claims_existing_matches_once(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        test_session.add(
            Location(
                location_group_id=test_location_group.location_group_id,
                name="Shared Match",
                contact_name="Shared Match",
                address="Formatted 44 Main St",
                phone_primary="+14164164168",
                num_children=2,
                delivery_type="Family",
            )
        )
        await test_session.commit()

        request = import_review_request(
            [
                {
                    "Name": "Shared Match",
                    "Address": "44 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164169",
                    "Children": "2",
                },
                {
                    "Name": "Different Name",
                    "Address": "44 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164168",
                    "Children": "2",
                },
            ]
        )

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert len(body["changed"]) == 1
        assert len(body["net_new"]) == 1

    @pytest.mark.asyncio
    async def test_review_locations_revives_previously_stale_location(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        fake_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: fake_maps}
        )
        stale_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Returning Family",
            contact_name="Returning Family",
            address="Formatted 55 Main St",
            phone_primary="+14164164168",
            num_children=3,
            delivery_type="Family",
            in_roster=False,
        )
        test_session.add(stale_location)
        await test_session.commit()

        request = import_review_request(
            [
                {
                    "Name": "Returning Family",
                    "Address": "55 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164168",
                    "Children": "3",
                }
            ]
        )

        response = await async_client.post("/locations/import/preview", **request)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["net_new"] == []
        assert body["stale"] == []
        assert len(body["changed"]) == 1
        assert body["changed"][0]["location_id"] == str(stale_location.location_id)

    @pytest.mark.asyncio
    async def test_ingest_locations_applies_stale_and_changed_rows(
        self,
        client_with_overrides: Any,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        from sqlmodel import select

        from app.models.note import Note
        from app.models.note_chain import NoteChain

        review_maps = FakeGoogleMapsClient()
        async_client = await client_with_overrides(
            {get_google_maps_client: lambda: review_maps}
        )
        note_chain = NoteChain()
        test_session.add(note_chain)
        await test_session.flush()
        existing_note = Note(
            note_chain_id=note_chain.note_chain_id,
            message="keep this note history",
        )
        test_session.add(existing_note)
        address_change = Location(
            location_group_id=test_location_group.location_group_id,
            name="Address Change Family",
            contact_name="Address Change Family",
            address="Formatted Old Address",
            phone_primary="+14164164169",
            num_children=2,
            delivery_type="Family",
            note_chain_id=note_chain.note_chain_id,
        )
        phone_change = Location(
            location_group_id=test_location_group.location_group_id,
            name="Phone Change Family",
            contact_name="Phone Change Family",
            address="Formatted 3 Main St",
            phone_primary="+14164164170",
            num_children=3,
            delivery_type="Family",
        )
        stale = Location(
            location_group_id=test_location_group.location_group_id,
            name="Stale Family",
            contact_name="Stale Family",
            address="Formatted 9 Main St",
            phone_primary="+14165550100",
            num_children=4,
            delivery_type="Family",
        )
        test_session.add_all([address_change, phone_change, stale])
        await test_session.commit()

        review_request = import_review_request(
            [
                {
                    "Name": "Address Change Family",
                    "Address": "New Address",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164169",
                    "Children": "2",
                },
                {
                    "Name": "Phone Change Family",
                    "Address": "3 Main St",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+15195550123",
                    "Children": "3",
                },
                {
                    "Name": "Net New Family",
                    "Address": "4 Main St",
                    "Delivery Group": "New Group",
                    "Phone": "+14164164171",
                    "Children": "5",
                },
            ]
        )
        review_response = await async_client.post(
            "/locations/import/preview", **review_request
        )
        assert review_response.status_code == 200

        ingest_maps = FakeGoogleMapsClient()
        ingest_client = await client_with_overrides(
            {get_google_maps_client: lambda: ingest_maps}
        )
        ingest_response = await ingest_client.post(
            "/locations/import", **review_request
        )

        assert ingest_response.status_code == 200
        # Applying replans, so it geocodes what planning needs — the file's own
        # addresses, in file order, each looked up once. None are skipped here
        # because these fixtures were stored without coordinates; a roster row
        # that has them is served from the database instead.
        assert ingest_maps.calls == ["New Address", "3 Main St", "4 Main St"]
        body = ingest_response.json()
        assert len(body["created"]) == 2
        assert len(body["archived"]) == 2

        await test_session.refresh(address_change)
        await test_session.refresh(phone_change)
        await test_session.refresh(stale)
        assert address_change.in_roster is False
        assert stale.in_roster is False
        assert phone_change.in_roster is True
        assert phone_change.phone_primary == "tel:+1-519-555-0123"

        result = await test_session.execute(
            select(Location).where(Location.contact_name == "Address Change Family")
        )
        address_change_locations = list(result.scalars().all())
        replacement = next(
            loc
            for loc in address_change_locations
            if loc.location_id != address_change.location_id
        )
        assert replacement.in_roster is True
        assert replacement.note_chain_id == note_chain.note_chain_id
        assert replacement.address == "Formatted New Address"
        retained_note = await test_session.get(Note, existing_note.note_id)
        assert retained_note is not None
        assert retained_note.note_chain_id == replacement.note_chain_id

    @pytest.mark.asyncio
    async def test_apply_import_refuses_a_file_with_validation_errors(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """Applying replans, so a file the preview rejected cannot be applied.

        The Continue button already gates on this, but the button is not what
        enforces it: the same planner runs on both calls, so a caller going
        straight to apply is refused on the same grounds and writes nothing.
        """
        request = import_review_request(
            [
                {
                    "Name": "No Address Family",
                    "Address": "",
                    "Delivery Group": test_location_group.name,
                    "Phone": "+14164164168",
                    "Children": "2",
                },
            ]
        )

        preview = await async_client.post("/locations/import/preview", **request)
        assert preview.status_code == 200
        assert preview.json()["success"] is False

        response = await async_client.post("/locations/import", **request)

        assert response.status_code == 400
        assert "validation errors" in response.json()["detail"]

        from sqlmodel import select

        remaining = await test_session.execute(select(Location))
        assert remaining.scalars().all() == []


class TestLocationGroupRoutes:
    """Test suite for location group API routes."""

    @pytest.mark.asyncio
    async def test_get_location_groups_empty(self, async_client: AsyncClient) -> None:
        """GET /location-groups returns an empty list when none exist."""
        response = await async_client.get("/location-groups/")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    async def test_create_location_group_links_locations(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        sample_location_group_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """POST /location-groups creates a group, links (reassigns) the given
        locations, and returns an accurate num_locations.

        Regression test for the 500 from reading the computed num_locations off
        a lazily-loaded relationship on the async session, and for the FK
        actually being updated to the new group.
        """
        # Create two locations (each starts in the bootstrap group)
        location_ids = []
        for i in range(2):
            data = {
                **sample_location_data,
                "contact_name": f"Contact {i}",
                "location_group_id": str(test_location_group.location_group_id),
            }
            create_response = await async_client.post("/locations/", json=data)
            assert create_response.status_code == 201
            location_ids.append(create_response.json()["location_id"])

        # Create a new group that takes over those locations
        response = await async_client.post(
            "/location-groups/",
            json={**sample_location_group_data, "location_ids": location_ids},
        )
        assert response.status_code == 201
        group = response.json()
        assert group["name"] == sample_location_group_data["name"]
        assert group["num_locations"] == 2

        # Each location now reports the new group via its FK
        for location_id in location_ids:
            loc = (await async_client.get(f"/locations/{location_id}")).json()
            assert loc["location_group_id"] == group["location_group_id"]

    @pytest.mark.asyncio
    async def test_create_location_group_requires_location_ids(
        self,
        async_client: AsyncClient,
        sample_location_group_data: dict[str, Any],
    ) -> None:
        """POST /location-groups rejects an empty location_ids list."""
        response = await async_client.post(
            "/location-groups/",
            json={**sample_location_group_data, "location_ids": []},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_get_location_groups_with_data(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """GET /location-groups returns groups with num_locations populated."""
        await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )

        response = await async_client.get("/location-groups/")
        assert response.status_code == 200
        groups = response.json()
        assert len(groups) == 1
        assert groups[0]["location_group_id"] == str(
            test_location_group.location_group_id
        )
        assert groups[0]["num_locations"] == 1

    @pytest.mark.asyncio
    async def test_create_location_group_skips_unknown_location_id(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        sample_location_group_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Unknown location_ids are warned and skipped, not fatal — the group
        is still created and links only the locations that exist."""
        create_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        location_id = create_response.json()["location_id"]
        unknown_id = str(uuid4())

        response = await async_client.post(
            "/location-groups/",
            json={
                **sample_location_group_data,
                "location_ids": [location_id, unknown_id],
            },
        )
        assert response.status_code == 201
        # Only the real location was linked
        assert response.json()["num_locations"] == 1

    @pytest.mark.asyncio
    async def test_create_location_group_reassigns_existing_location(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        sample_location_group_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """A location is moved from its current group to a new group when the
        new group's create references it (and the old group loses it)."""
        create_response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        location_id = create_response.json()["location_id"]

        group_b = (
            await async_client.post(
                "/location-groups/",
                json={
                    **sample_location_group_data,
                    "name": "Group B",
                    "location_ids": [location_id],
                },
            )
        ).json()

        # The location now points at B, and B reports it
        assert group_b["num_locations"] == 1
        loc = (await async_client.get(f"/locations/{location_id}")).json()
        assert loc["location_group_id"] == group_b["location_group_id"]

        # The original (bootstrap) group no longer counts it
        groups = {
            g["location_group_id"]: g
            for g in (await async_client.get("/location-groups/")).json()
        }
        assert groups[str(test_location_group.location_group_id)]["num_locations"] == 0
        assert groups[group_b["location_group_id"]]["num_locations"] == 1

    @pytest.mark.asyncio
    async def test_update_location_group(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """PATCH /location-groups/{id} updates fields and returns the group
        with num_locations populated (regression: previously 500'd reading the
        lazily-loaded num_locations)."""
        await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )

        response = await async_client.patch(
            f"/location-groups/{test_location_group.location_group_id}",
            json={"name": "Renamed Group"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Renamed Group"
        assert data["num_locations"] == 1

    @pytest.mark.asyncio
    async def test_update_location_group_not_found(
        self, async_client: AsyncClient
    ) -> None:
        """PATCH /location-groups/{id} returns 404 for a non-existent group."""
        response = await async_client.patch(
            f"/location-groups/{uuid4()}", json={"name": "Nope"}
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_empty_location_group(
        self, async_client: AsyncClient, test_location_group: Any
    ) -> None:
        """DELETE /location-groups/{id} removes a group that has no locations."""
        response = await async_client.delete(
            f"/location-groups/{test_location_group.location_group_id}"
        )
        assert response.status_code == 204
        assert (await async_client.get("/location-groups/")).json() == []

    @pytest.mark.asyncio
    async def test_delete_location_group_with_locations_conflicts(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """DELETE /location-groups/{id} returns 409 when the group still has
        locations — they require a group, so can't be orphaned."""
        await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": str(test_location_group.location_group_id),
            },
        )
        response = await async_client.delete(
            f"/location-groups/{test_location_group.location_group_id}"
        )
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_get_location_group_by_id(
        self, async_client: AsyncClient, test_location_group: Any
    ) -> None:
        """GET /location-groups/{id} returns the group."""
        response = await async_client.get(
            f"/location-groups/{test_location_group.location_group_id}"
        )
        assert response.status_code == 200
        assert response.json()["location_group_id"] == str(
            test_location_group.location_group_id
        )

    @pytest.mark.asyncio
    async def test_get_location_group_not_found(
        self, async_client: AsyncClient
    ) -> None:
        """GET /location-groups/{id} returns 404 for an unknown id."""
        response = await async_client.get(f"/location-groups/{uuid4()}")
        assert response.status_code == 404


class TestRouteRoutes:
    """Test suite for route API routes."""

    @pytest.mark.asyncio
    async def test_get_routes_empty(self, async_client: AsyncClient) -> None:
        """Test GET /routes returns empty paginated response when no routes exist."""
        response = await async_client.get("/routes")
        assert response.status_code == 200
        data = response.json()
        assert data["items"] == []
        assert data["total"] == 0
        assert data["page"] == 1
        assert data["total_pages"] == 0

    @pytest.mark.asyncio
    async def test_get_routes_date_filter_accepts_a_plain_date(
        self, async_client: AsyncClient
    ) -> None:
        """drive_date is date-only, so the filters take a date."""
        response = await async_client.get(
            "/routes?start_date=2024-01-01&end_date=2024-12-31"
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_get_routes_rejects_an_unparseable_date(
        self, async_client: AsyncClient
    ) -> None:
        """A bad date is a client error, not a 500.

        These params were typed `str` and parsed by hand inside the service, so
        anything the parser choked on surfaced as an unhandled ValueError.
        Declaring them as dates moves the rejection into FastAPI's validation.
        """
        response = await async_client.get("/routes?start_date=not-a-date")
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_get_routes_with_data(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route: Any,
        test_location_group: Any,
    ) -> None:
        """Test GET /routes returns paginated list of routes."""
        from app.models.location import Location
        from app.models.route_stop import RouteStop

        loc_a = Location(
            location_group_id=test_location_group.location_group_id,
            name="Route Stop A",
            contact_name="Route Stop A",
            address="1 Route St",
            phone_primary="tel:+1-519-576-0001",
            num_children=6,
            delivery_type="Family",
        )
        loc_b = Location(
            location_group_id=test_location_group.location_group_id,
            name="Route Stop B",
            contact_name="Route Stop B",
            address="2 Route St",
            phone_primary="tel:+1-519-576-0002",
            num_children=10,
            delivery_type="Family",
        )
        test_session.add_all([loc_a, loc_b])
        await test_session.commit()
        await test_session.refresh(loc_a)
        await test_session.refresh(loc_b)
        test_session.add_all(
            [
                RouteStop(
                    route_id=test_route.route_id,
                    location_id=loc_a.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=test_route.route_id,
                    location_id=loc_b.location_id,
                    stop_number=2,
                ),
            ]
        )
        await test_session.commit()

        # A second route in a later-dated group, to exercise drive_date ordering.
        later_group = RouteGroup(name="Later Group", drive_date=date(2024, 6, 1))
        test_session.add(later_group)
        await test_session.commit()
        await test_session.refresh(later_group)
        later_route = Route(
            name="Later Route",
            length=1.0,
            route_group_id=later_group.route_group_id,
        )
        test_session.add(later_route)
        await test_session.commit()
        await test_session.refresh(later_route)

        response = await async_client.get("/routes")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data["items"], list)
        route = next(
            item
            for item in data["items"]
            if item["route_id"] == str(test_route.route_id)
        )
        assert route["num_stops"] == 2
        assert route["box_total"] == 8
        # List rows carry start_time (None until the route is scheduled).
        assert route["start_time"] is None

        # Default order is ascending by drive_date (oldest-first); the
        # earlier-dated test_route precedes the later one.
        asc_ids = [item["route_id"] for item in data["items"]]
        assert asc_ids.index(str(test_route.route_id)) < asc_ids.index(
            str(later_route.route_id)
        )

        # order=desc reverses it (most-recent-first), powering the past feed.
        desc = await async_client.get("/routes?order=desc")
        assert desc.status_code == 200
        desc_ids = [item["route_id"] for item in desc.json()["items"]]
        assert desc_ids.index(str(later_route.route_id)) < desc_ids.index(
            str(test_route.route_id)
        )

    @pytest.mark.asyncio
    async def test_get_routes_search_by_driver_name(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
        test_driver: Any,
    ) -> None:
        """GET /routes?search matches (case-insensitively) the driver's name."""
        assigned = Route(
            name="Assigned Route",
            length=1.0,
            route_group_id=test_route_group.route_group_id,
            driver_id=test_driver.driver_id,
            start_time=time(8, 0),
        )
        unassigned = Route(
            name="Unassigned Route",
            length=1.0,
            route_group_id=test_route_group.route_group_id,
        )
        test_session.add_all([assigned, unassigned])
        await test_session.commit()
        await test_session.refresh(assigned)

        # test_driver is "John Doe"; a case-insensitive fragment matches only
        # the assigned route (the unassigned one has no driver name).
        resp = await async_client.get("/routes?search=john")
        assert resp.status_code == 200
        assert {item["route_id"] for item in resp.json()["items"]} == {
            str(assigned.route_id)
        }

        # A name that matches nobody returns no rows.
        empty = await async_client.get("/routes?search=nobody")
        assert empty.status_code == 200
        assert empty.json()["items"] == []

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_get_routes_search_by_route_and_group_name(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
    ) -> None:
        """GET /routes?search also matches the route's and its group's name.

        Group name is the useful one on the Routes tab: routes are named
        "Route {n}" per group, so the name alone never identifies one.
        """
        from app.models.route_group import RouteGroup

        cambridge = RouteGroup(
            name="Tuesday A - Cambridge North",
            notes="",
            drive_date=date(2024, 1, 16),
        )
        test_session.add(cambridge)
        await test_session.commit()
        await test_session.refresh(cambridge)

        in_cambridge = Route(
            name="Route 1", length=1.0, route_group_id=cambridge.route_group_id
        )
        elsewhere = Route(
            name="Route 2",
            length=1.0,
            route_group_id=test_route_group.route_group_id,
        )
        test_session.add_all([in_cambridge, elsewhere])
        await test_session.commit()
        await test_session.refresh(in_cambridge)
        await test_session.refresh(elsewhere)

        async def ids_for(term: str) -> set[str]:
            response = await async_client.get("/routes", params={"search": term})
            assert response.status_code == 200
            return {item["route_id"] for item in response.json()["items"]}

        # Group name narrows to that group's routes — and an unassigned route
        # matches, which a driver-name-only search could never do.
        assert await ids_for("cambridge") == {str(in_cambridge.route_id)}
        assert await ids_for("CAMBRIDGE") == {str(in_cambridge.route_id)}
        # The route's own name matches too, but is only unique within a group.
        assert await ids_for("Route 2") == {str(elsewhere.route_id)}
        assert await ids_for("zzz no such thing") == set()

    @pytest.mark.asyncio
    async def test_get_routes_orders_by_route_number(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
    ) -> None:
        """Routes sort by the number in their name, not by the name as text.

        Names are generated as "Route {n}", so a text sort lists route 10
        before route 2 as soon as a group has ten of them.
        """
        numbers = [7, 12, 1, 10, 3, 11, 2, 5, 9, 4, 8, 6]
        test_session.add_all(
            [
                Route(
                    name=f"Route {n}",
                    length=1.0,
                    route_group_id=test_route_group.route_group_id,
                )
                for n in numbers
            ]
        )
        await test_session.commit()

        response = await async_client.get("/routes")
        assert response.status_code == 200
        assert [item["name"] for item in response.json()["items"]] == [
            f"Route {n}" for n in range(1, 13)
        ]

    @pytest.mark.asyncio
    async def test_get_routes_orders_renamed_routes_naturally(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
    ) -> None:
        """A renamed route sorts among the names, not among the numbers.

        Route.name is editable, so nothing guarantees the "Route {n}" shape.
        Sorting on the number alone would put "3rd shift" between "Route 2"
        and "Route 4"; the text before the number orders these first. Case is
        ignored, so a lowercase "route 1" still sorts with the numbered
        routes rather than after every capitalised name.
        """
        names = [
            "Zebra loop",
            "Route 10",
            "Cambridge",
            "Route 2",
            "3rd shift",
            "route 1",
            "Airport run",
        ]
        test_session.add_all(
            [
                Route(
                    name=name,
                    length=1.0,
                    route_group_id=test_route_group.route_group_id,
                )
                for name in names
            ]
        )
        await test_session.commit()

        response = await async_client.get("/routes")
        assert response.status_code == 200
        assert [item["name"] for item in response.json()["items"]] == [
            "3rd shift",
            "Airport run",
            "Cambridge",
            "route 1",
            "Route 2",
            "Route 10",
            "Zebra loop",
        ]

    @pytest.mark.asyncio
    async def test_get_routes_orders_case_variants_adjacently_and_stably(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
    ) -> None:
        """Names differing only in case tie on the lowered key.

        The raw name breaks that tie, so the pair is adjacent and the order
        repeats. Which of the two comes first is the database collation's
        call, so it isn't asserted here.
        """
        names = ["route 1", "Route 1", "Cambridge", "Route 2"]
        test_session.add_all(
            [
                Route(
                    name=name,
                    length=1.0,
                    route_group_id=test_route_group.route_group_id,
                )
                for name in names
            ]
        )
        await test_session.commit()

        first = await async_client.get("/routes")
        assert first.status_code == 200
        ordered = [item["name"] for item in first.json()["items"]]
        assert ordered[0] == "Cambridge"
        assert set(ordered[1:3]) == {"Route 1", "route 1"}
        assert ordered[3] == "Route 2"

        # Same order on a second read: the tie is broken by the name, not left
        # to the database to resolve differently each time.
        second = await async_client.get("/routes")
        assert [item["name"] for item in second.json()["items"]] == ordered

    @pytest.mark.asyncio
    async def test_get_routes_tolerates_an_oversized_number_in_a_name(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
    ) -> None:
        """A digit run too long for an int must not blow up the listing."""
        test_session.add_all(
            [
                Route(
                    name="Route 999999999999999999999",
                    length=1.0,
                    route_group_id=test_route_group.route_group_id,
                ),
                Route(
                    name="Route 1",
                    length=1.0,
                    route_group_id=test_route_group.route_group_id,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get("/routes")
        assert response.status_code == 200
        assert [item["name"] for item in response.json()["items"]] == [
            "Route 1",
            "Route 999999999999999999999",
        ]

    @pytest.mark.asyncio
    async def test_get_routes_returns_derived_row_values(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
        test_location_group: Any,
        test_driver: Any,
    ) -> None:
        """The list rows carry the values the Routes tab renders.

        delivery_type, driver_name and status are computed in the query rather
        than stored, so nothing else catches them going wrong: the filters can
        all pass while the displayed row is derived some other way. This pins
        the values themselves, including the empty route that has no stop to
        read a delivery type from.
        """
        location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Derived",
            contact_name="Derived",
            address="1 Derived St",
            phone_primary="tel:+1-519-576-0009",
            delivery_type="School",
            num_children=3,
        )
        test_session.add(location)
        await test_session.flush()

        served = Route(
            name="Served",
            length=4.2,
            route_group_id=test_route_group.route_group_id,
            driver_id=test_driver.driver_id,
            # An assigned route must carry a start time (see the
            # ck_routes_assigned_route_has_start_time constraint).
            start_time=time(8, 0),
        )
        empty = Route(
            name="Empty", length=0.0, route_group_id=test_route_group.route_group_id
        )
        test_session.add_all([served, empty])
        await test_session.flush()
        test_session.add(
            RouteStop(
                route_id=served.route_id,
                location_id=location.location_id,
                stop_number=1,
            )
        )
        await test_session.commit()
        await test_session.refresh(served)
        await test_session.refresh(empty)

        response = await async_client.get("/routes")
        assert response.status_code == 200
        rows = {item["route_id"]: item for item in response.json()["items"]}

        served_row = rows[str(served.route_id)]
        # Read off the stop's location, not off the group.
        assert served_row["delivery_type"] == "School"
        assert served_row["driver_name"] == "John Doe"
        assert served_row["group_name"] == test_route_group.name
        assert served_row["route_group_id"] == str(test_route_group.route_group_id)
        assert served_row["num_stops"] == 1

        empty_row = rows[str(empty.route_id)]
        # No stops -> no location -> no delivery type, and no driver assigned.
        assert empty_row["delivery_type"] is None
        assert empty_row["driver_name"] is None
        assert empty_row["num_stops"] == 0

        # Both routes share a group, so they share its drive_date and status.
        expected_status = (
            RouteStatusEnum.UPCOMING
            if test_route_group.drive_date >= today_local()
            else RouteStatusEnum.COMPLETED
        )
        assert served_row["status"] == expected_status.value
        assert empty_row["status"] == expected_status.value

    @pytest.mark.asyncio
    async def test_get_routes_filters_by_driver_assignment_status(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
        test_driver: Any,
    ) -> None:
        """Routes driver-status filter is per route: Assigned = has a driver."""
        assigned = Route(
            name="Assigned",
            length=1.0,
            route_group_id=test_route_group.route_group_id,
            driver_id=test_driver.driver_id,
            start_time=time(8, 0),
        )
        unassigned = Route(
            name="Unassigned",
            length=1.0,
            route_group_id=test_route_group.route_group_id,
        )
        test_session.add_all([assigned, unassigned])
        await test_session.commit()
        await test_session.refresh(assigned)
        await test_session.refresh(unassigned)

        a = await async_client.get(
            "/routes", params={"driver_assignment_status": "Assigned"}
        )
        assert {r["route_id"] for r in a.json()["items"]} == {str(assigned.route_id)}
        assert a.json()["items"][0]["driver_id"] == str(test_driver.driver_id)

        u = await async_client.get(
            "/routes", params={"driver_assignment_status": "Unassigned"}
        )
        assert {r["route_id"] for r in u.json()["items"]} == {str(unassigned.route_id)}
        assert u.json()["items"][0]["driver_id"] is None

    @pytest.mark.asyncio
    async def test_get_routes_filters_by_route_group_and_location(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
        test_location_group: Any,
    ) -> None:
        """route_group_id narrows to that group's routes, location_id to routes
        stopping there; omitted, returns all."""
        other_group = RouteGroup(name="Other", drive_date=test_route_group.drive_date)
        test_session.add(other_group)
        await test_session.flush()
        mine = Route(
            name="Mine", length=1.0, route_group_id=test_route_group.route_group_id
        )
        theirs = Route(
            name="Theirs", length=1.0, route_group_id=other_group.route_group_id
        )
        test_session.add_all([mine, theirs])
        await test_session.commit()
        await test_session.refresh(mine)
        await test_session.refresh(theirs)

        scoped = await async_client.get(
            "/routes", params={"route_group_id": str(test_route_group.route_group_id)}
        )
        assert {r["route_id"] for r in scoped.json()["items"]} == {str(mine.route_id)}

        location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Stop",
            contact_name="Stop",
            address="1 Stop St",
            phone_primary="tel:+1-519-576-0000",
            delivery_type="Family",
        )
        test_session.add(location)
        await test_session.flush()
        test_session.add(
            RouteStop(
                route_id=theirs.route_id,
                location_id=location.location_id,
                stop_number=1,
            )
        )
        await test_session.commit()

        by_location = await async_client.get(
            "/routes", params={"location_id": str(location.location_id)}
        )
        assert {r["route_id"] for r in by_location.json()["items"]} == {
            str(theirs.route_id)
        }

        unscoped = await async_client.get("/routes")
        unscoped_ids = {r["route_id"] for r in unscoped.json()["items"]}
        assert {str(mine.route_id), str(theirs.route_id)} <= unscoped_ids

    @pytest.mark.asyncio
    async def test_get_routes_filters_by_status(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
    ) -> None:
        """Routes status filter: Upcoming = today or later, Completed = earlier."""
        future_group = RouteGroup(name="Future", drive_date=date(2099, 1, 1))
        past_group = RouteGroup(name="Past", drive_date=date(2020, 1, 1))
        test_session.add_all([future_group, past_group])
        await test_session.flush()
        upcoming = Route(
            name="Upcoming", length=1.0, route_group_id=future_group.route_group_id
        )
        completed = Route(
            name="Completed", length=1.0, route_group_id=past_group.route_group_id
        )
        test_session.add_all([upcoming, completed])
        await test_session.commit()
        await test_session.refresh(upcoming)
        await test_session.refresh(completed)

        up = await async_client.get("/routes", params={"route_status": "Upcoming"})
        up_ids = {r["route_id"] for r in up.json()["items"]}
        assert str(upcoming.route_id) in up_ids
        assert str(completed.route_id) not in up_ids

        done = await async_client.get("/routes", params={"route_status": "Completed"})
        done_ids = {r["route_id"] for r in done.json()["items"]}
        assert str(completed.route_id) in done_ids
        assert str(upcoming.route_id) not in done_ids

    @pytest.mark.asyncio
    async def test_get_routes_filters_by_delivery_type(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
        test_location_group: Any,
    ) -> None:
        """A route matches a delivery type when a stop's location has it."""
        fam_loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Fam",
            contact_name="Fam",
            address="1 Fam St",
            phone_primary="tel:+1-519-576-0001",
            delivery_type="Family",
            num_children=2,
        )
        sch_loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Sch",
            contact_name="Sch",
            address="2 Sch St",
            phone_primary="tel:+1-519-576-0002",
            delivery_type="School",
            num_children=2,
        )
        test_session.add_all([fam_loc, sch_loc])
        await test_session.flush()
        fam_route = Route(
            name="FamRoute", length=1.0, route_group_id=test_route_group.route_group_id
        )
        sch_route = Route(
            name="SchRoute", length=1.0, route_group_id=test_route_group.route_group_id
        )
        test_session.add_all([fam_route, sch_route])
        await test_session.flush()
        test_session.add_all(
            [
                RouteStop(
                    route_id=fam_route.route_id,
                    location_id=fam_loc.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=sch_route.route_id,
                    location_id=sch_loc.location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()
        await test_session.refresh(fam_route)
        await test_session.refresh(sch_route)

        fam = await async_client.get("/routes", params={"delivery_type": "Family"})
        assert fam.status_code == 200
        fam_ids = {r["route_id"] for r in fam.json()["items"]}
        assert str(fam_route.route_id) in fam_ids
        assert str(sch_route.route_id) not in fam_ids

    @pytest.mark.asyncio
    async def test_get_routes_sort_by_status_spans_pages(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
    ) -> None:
        """sort_by applies before pagination, so page 1 holds the first row overall."""
        future_group = RouteGroup(name="Future", drive_date=date(2099, 1, 1))
        past_group = RouteGroup(name="Past", drive_date=date(2020, 1, 1))
        test_session.add_all([future_group, past_group])
        await test_session.flush()
        # Upcoming first by date, so a page-only sort would leave it on page 1.
        test_session.add_all(
            [
                Route(
                    name="Up", length=1.0, route_group_id=future_group.route_group_id
                ),
                Route(
                    name="Done", length=1.0, route_group_id=past_group.route_group_id
                ),
            ]
        )
        await test_session.commit()

        async def statuses(order: str) -> list[str]:
            pages = [
                await async_client.get(
                    "/routes",
                    params={
                        "sort_by": "status",
                        "order": order,
                        "page": n,
                        "page_size": 1,
                    },
                )
                for n in (1, 2)
            ]
            return [p.json()["items"][0]["status"] for p in pages]

        assert await statuses("asc") == ["Completed", "Upcoming"]
        assert await statuses("desc") == ["Upcoming", "Completed"]

    @pytest.mark.asyncio
    async def test_get_routes_sort_by_delivery_type_puts_nulls_last(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
        test_location_group: Any,
    ) -> None:
        """A route with no stops has no delivery type and sorts last both ways."""
        locs = [
            Location(
                location_group_id=test_location_group.location_group_id,
                name=dt,
                contact_name=dt,
                address=f"{i} {dt} St",
                phone_primary=f"tel:+1-519-576-000{i}",
                delivery_type=dt,
                num_children=2,
            )
            for i, dt in enumerate(["Family", "School"], start=1)
        ]
        test_session.add_all(locs)
        await test_session.flush()
        routes = [
            Route(name=n, length=1.0, route_group_id=test_route_group.route_group_id)
            for n in ("SchRoute", "EmptyRoute", "FamRoute")
        ]
        test_session.add_all(routes)
        await test_session.flush()
        test_session.add_all(
            [
                RouteStop(
                    route_id=routes[0].route_id,
                    location_id=locs[1].location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=routes[2].route_id,
                    location_id=locs[0].location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        async def types(order: str) -> list[str | None]:
            res = await async_client.get(
                "/routes", params={"sort_by": "delivery_type", "order": order}
            )
            assert res.status_code == 200
            return [r["delivery_type"] for r in res.json()["items"]]

        assert await types("asc") == ["Family", "School", None]
        assert await types("desc") == ["School", "Family", None]

    @pytest.mark.asyncio
    async def test_get_routes_sort_ties_fall_back_to_drive_date(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
    ) -> None:
        """Rows with the same status come back oldest drive date first."""
        groups = [
            RouteGroup(name=f"G{d}", drive_date=date(2099, 1, d)) for d in (3, 1, 2)
        ]
        test_session.add_all(groups)
        await test_session.flush()
        test_session.add_all(
            [
                Route(name="R", length=1.0, route_group_id=g.route_group_id)
                for g in groups
            ]
        )
        await test_session.commit()

        for order in ("asc", "desc"):
            res = await async_client.get(
                "/routes", params={"sort_by": "status", "order": order}
            )
            dates = [r["drive_date"] for r in res.json()["items"]]
            assert dates == ["2099-01-01", "2099-01-02", "2099-01-03"]

    @pytest.mark.asyncio
    async def test_get_routes_sort_by_group_name_spans_pages(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
    ) -> None:
        """Group name sorts before pagination; date order would be the reverse."""
        groups = [
            RouteGroup(name="Beta", drive_date=date(2099, 1, 1)),
            RouteGroup(name="Alpha", drive_date=date(2099, 1, 2)),
        ]
        test_session.add_all(groups)
        await test_session.flush()
        test_session.add_all(
            [
                Route(name="R", length=1.0, route_group_id=g.route_group_id)
                for g in groups
            ]
        )
        await test_session.commit()

        async def names(order: str) -> list[str]:
            pages = [
                await async_client.get(
                    "/routes",
                    params={
                        "sort_by": "group_name",
                        "order": order,
                        "page": n,
                        "page_size": 1,
                    },
                )
                for n in (1, 2)
            ]
            return [p.json()["items"][0]["group_name"] for p in pages]

        assert await names("asc") == ["Alpha", "Beta"]
        assert await names("desc") == ["Beta", "Alpha"]

    @pytest.mark.asyncio
    async def test_get_routes_rejects_unknown_sort_by(
        self, async_client: AsyncClient
    ) -> None:
        res = await async_client.get("/routes", params={"sort_by": "length"})
        assert res.status_code == 422

    @pytest.mark.asyncio
    async def test_get_routes_uses_snapshotted_box_totals_for_frozen_routes(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """GET /routes uses frozen stop snapshots for completed routes."""
        from app.models.location import Location
        from app.models.route import Route
        from app.models.route_group import RouteGroup
        from app.models.route_snapshot import RouteSnapshot
        from app.models.route_stop import RouteStop
        from app.models.route_stop_snapshot import RouteStopSnapshot

        past_group = RouteGroup(
            name="Past Route Group",
            notes="",
            drive_date=today_local() - timedelta(days=7),
        )
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Frozen Stop",
            contact_name="Frozen Stop",
            address="1 Frozen St",
            phone_primary="tel:+1-519-576-0009",
            num_children=6,
            delivery_type="Family",
        )
        test_session.add_all([past_group, loc])
        await test_session.commit()
        await test_session.refresh(past_group)
        await test_session.refresh(loc)

        route = Route(
            name="Frozen Route",
            length=4.0,
            route_group_id=past_group.route_group_id,
        )
        test_session.add(route)
        await test_session.commit()
        await test_session.refresh(route)

        stop = RouteStop(
            route_id=route.route_id,
            location_id=loc.location_id,
            stop_number=1,
        )
        test_session.add(stop)
        await test_session.commit()
        await test_session.refresh(stop)

        test_session.add(
            RouteSnapshot(
                route_id=route.route_id,
                start_address="Warehouse",
                start_latitude=0.0,
                start_longitude=0.0,
            )
        )
        test_session.add(
            RouteStopSnapshot(
                route_stop_id=stop.route_stop_id,
                address=loc.address,
                contact_name=loc.contact_name,
                phone_primary=loc.phone_primary,
                num_children=8,
                latitude=loc.latitude or 0.0,
                longitude=loc.longitude or 0.0,
            )
        )
        await test_session.commit()

        # Mutate the live location after the route is frozen; the list should
        # still read the snapshotted count.
        loc.num_children = 1
        await test_session.commit()

        response = await async_client.get("/routes")
        assert response.status_code == 200
        data = response.json()
        route_item = next(
            item for item in data["items"] if item["route_id"] == str(route.route_id)
        )
        assert route_item["num_stops"] == 1
        assert route_item["box_total"] == 4

    @pytest.mark.asyncio
    async def test_get_route_by_id(
        self, async_client: AsyncClient, test_route: Any
    ) -> None:
        """GET /routes/{id} returns the route with an (empty) stops list."""
        response = await async_client.get(f"/routes/{test_route.route_id}")
        assert response.status_code == 200
        body = response.json()
        assert body["route_id"] == str(test_route.route_id)
        assert body["stops"] == []
        # drive_date is sourced from the route's group; with no stops there's no
        # location to read a delivery_type from.
        assert body["drive_date"] is not None
        assert body["delivery_type"] is None

    @pytest.mark.asyncio
    async def test_get_route_by_id_embeds_ordered_stops(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route: Any,
        test_location_group: Any,
    ) -> None:
        """GET /routes/{id} embeds stops in sequence order with per-stop detail,
        read live from Location for an upcoming route."""
        # Build locations directly (not via POST /locations, which geocodes the
        # address); attach a note chain to each so note_chain_id is populated.
        chain_a = NoteChain()
        chain_b = NoteChain()
        loc_a = Location(
            location_group_id=test_location_group.location_group_id,
            name="Stop A",
            contact_name="Alice",
            address="1 A St",
            phone_primary="tel:+1-519-576-0001",
            phone_secondary="tel:+1-519-576-9991",
            num_children=6,
            delivery_type="Family",
            latitude=43.4643,
            longitude=-80.5204,
        )
        # Deliberately left ungeocoded, to prove the coordinates come back null
        # rather than the endpoint failing.
        loc_b = Location(
            location_group_id=test_location_group.location_group_id,
            name="Stop B",
            contact_name="Bob",
            address="2 B St",
            phone_primary="tel:+1-519-576-0002",
            num_children=10,
            delivery_type="Family",
        )
        test_session.add_all([chain_a, chain_b, loc_a, loc_b])
        await test_session.commit()
        await test_session.refresh(chain_a)
        await test_session.refresh(chain_b)
        await test_session.refresh(loc_a)
        await test_session.refresh(loc_b)

        loc_a.note_chain_id = chain_a.note_chain_id
        loc_b.note_chain_id = chain_b.note_chain_id

        # Insert out of order to prove the response is sorted by stop_number.
        test_session.add_all(
            [
                RouteStop(
                    route_id=test_route.route_id,
                    location_id=loc_a.location_id,
                    stop_number=2,
                ),
                RouteStop(
                    route_id=test_route.route_id,
                    location_id=loc_b.location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get(f"/routes/{test_route.route_id}")
        assert response.status_code == 200
        body = response.json()
        stops = body["stops"]
        assert [s["stop_number"] for s in stops] == [1, 2]
        # drive_date from the group; delivery_type read from the stops' locations
        # (uniform across the route).
        assert body["drive_date"] is not None
        assert body["delivery_type"] == "Family"

        first, second = stops
        # Stop 1 -> loc_b
        assert first["location_id"] == str(loc_b.location_id)
        assert first["address"] == "2 B St"
        assert first["contact_name"] == "Bob"
        assert first["phone_primary"] == "tel:+1-519-576-0002"
        assert first["phone_secondary"] is None
        assert first["boxes"] == 5  # ceil(10 / 2)
        assert first["note_chain_id"] == str(chain_b.note_chain_id)
        # Stop 2 -> loc_a
        assert second["location_id"] == str(loc_a.location_id)
        assert second["address"] == "1 A St"
        assert second["phone_secondary"] == "tel:+1-519-576-9991"
        assert second["boxes"] == 3  # ceil(6 / 2)
        assert second["note_chain_id"] == str(chain_a.note_chain_id)
        # Coordinates feed the route map; live Location for an upcoming route,
        # and null for a location that hasn't been geocoded.
        assert first["latitude"] is None
        assert first["longitude"] is None
        assert second["latitude"] == 43.4643
        assert second["longitude"] == -80.5204

    @pytest.mark.asyncio
    async def test_get_route_by_id_uses_snapshot_for_frozen_stops(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """For a frozen (past) route, snapshotted stop fields (including both
        phone numbers) win over the mutated live Location; note_chain_id is
        live-only (note chains aren't snapshotted)."""
        note_chain = NoteChain()
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Frozen Fam",
            contact_name="Live Name",
            address="Live Addr",
            phone_primary="tel:+1-519-576-0000",
            phone_secondary="tel:+1-519-576-0005",
            num_children=2,
            delivery_type="Family",
        )
        past_group = RouteGroup(name="Past Group", drive_date=date(2024, 1, 1))
        test_session.add_all([note_chain, loc, past_group])
        await test_session.commit()
        await test_session.refresh(note_chain)
        await test_session.refresh(loc)
        await test_session.refresh(past_group)

        loc.note_chain_id = note_chain.note_chain_id
        await test_session.commit()

        route = Route(
            name="Frozen Route",
            length=2.0,
            route_group_id=past_group.route_group_id,
        )
        test_session.add(route)
        await test_session.commit()
        await test_session.refresh(route)

        stop = RouteStop(
            route_id=route.route_id,
            location_id=loc.location_id,
            stop_number=1,
        )
        test_session.add(stop)
        await test_session.commit()
        await test_session.refresh(stop)

        test_session.add(
            RouteStopSnapshot(
                route_stop_id=stop.route_stop_id,
                address="Frozen Addr",
                contact_name="Frozen Name",
                phone_primary="tel:+1-519-576-8888",
                phone_secondary="tel:+1-519-576-0008",
                num_children=8,
                latitude=43.4643,
                longitude=-80.5204,
            )
        )
        await test_session.commit()

        # Mutate the live location after the freeze; the response must ignore it
        # for snapshotted fields (including phone_secondary and coordinates).
        loc.address = "Changed Addr"
        loc.num_children = 1
        loc.phone_secondary = "tel:+1-519-576-9999"
        loc.latitude = 1.0
        loc.longitude = 2.0
        await test_session.commit()

        response = await async_client.get(f"/routes/{route.route_id}")
        assert response.status_code == 200
        stops = response.json()["stops"]
        assert len(stops) == 1
        stop_body = stops[0]
        # location_id is read from the live route_stop (not snapshotted).
        assert stop_body["location_id"] == str(loc.location_id)
        assert stop_body["address"] == "Frozen Addr"
        assert stop_body["contact_name"] == "Frozen Name"
        assert stop_body["phone_primary"] == "tel:+1-519-576-8888"
        # Secondary phone is snapshotted -> frozen value, not the mutated live one.
        assert stop_body["phone_secondary"] == "tel:+1-519-576-0008"
        # Ditto the coordinates: a past route maps where it actually went.
        assert stop_body["latitude"] == 43.4643
        assert stop_body["longitude"] == -80.5204
        assert stop_body["boxes"] == 4  # ceil(8 / 2) from snapshot, not live 1
        # Note chains aren't snapshotted -> note_chain_id is read live.
        assert stop_body["note_chain_id"] == str(note_chain.note_chain_id)

    @pytest.mark.asyncio
    async def test_get_route_not_found(self, async_client: AsyncClient) -> None:
        """GET /routes/{id} returns 404 for an unknown route."""
        response = await async_client.get(f"/routes/{uuid4()}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_route_not_found(self, async_client: AsyncClient) -> None:
        """DELETE /routes/{id} returns 404 for an unknown route."""
        response = await async_client.delete(f"/routes/{uuid4()}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_update_route_metadata(
        self, async_client: AsyncClient, test_route: Any
    ) -> None:
        """PATCH /routes/{id} with name/notes updates metadata (no re-route)."""
        response = await async_client.patch(
            f"/routes/{test_route.route_id}",
            json={"name": "Renamed Route", "notes": "updated"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Renamed Route"
        assert data["notes"] == "updated"

    @pytest.mark.asyncio
    async def test_assign_reassign_and_unassign_driver(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route: Any,
        test_driver: Any,
    ) -> None:
        """Full driver-assignment lifecycle via PATCH driver_id: assign (route
        drops out of the unassigned list), reassign to a different driver, and
        unassign with an explicit null (route returns to the unassigned list)."""
        from app.models.driver import Driver
        from app.models.user import User

        route_id = str(test_route.route_id)

        # Starts unassigned -> appears in the unassigned-only listing.
        unassigned = await async_client.get("/routes?unassigned_only=true")
        assert unassigned.status_code == 200
        assert route_id in {r["route_id"] for r in unassigned.json()["items"]}

        # Assign the driver (with a start time — they travel together).
        assign = await async_client.patch(
            f"/routes/{route_id}",
            json={"driver_id": str(test_driver.driver_id), "start_time": "08:30:00"},
        )
        assert assign.status_code == 200
        assert assign.json()["driver_id"] == str(test_driver.driver_id)
        assert assign.json()["start_time"] == "08:30:00"

        # No longer unassigned.
        unassigned_after = await async_client.get("/routes?unassigned_only=true")
        assert route_id not in {r["route_id"] for r in unassigned_after.json()["items"]}

        # The assigned start_time is surfaced on the list rows (driver homepage).
        listed = await async_client.get("/routes")
        listed_row = next(
            r for r in listed.json()["items"] if r["route_id"] == route_id
        )
        assert listed_row["start_time"] == "08:30:00"

        # Reassign to a second driver.
        other_user = User(
            first_name="Other",
            last_name="Driver",
            email="other-driver@test.dev",
            auth_id="other-drv",
        )
        test_session.add(other_user)
        other_driver = Driver(
            user_id=other_user.user_id,
            phone="+12125550000",
            address="9 Other St",
            license_plate="XYZ789",
            car_make_model="Honda Civic",
        )
        test_session.add(other_driver)
        await test_session.commit()
        await test_session.refresh(other_driver)

        reassign = await async_client.patch(
            f"/routes/{route_id}", json={"driver_id": str(other_driver.driver_id)}
        )
        assert reassign.status_code == 200
        assert reassign.json()["driver_id"] == str(other_driver.driver_id)

        # Unassign via explicit null -> driver_id and start_time both cleared,
        # route back in the unassigned listing.
        unassign = await async_client.patch(
            f"/routes/{route_id}", json={"driver_id": None, "start_time": None}
        )
        assert unassign.status_code == 200
        assert unassign.json()["driver_id"] is None
        assert unassign.json()["start_time"] is None

        unassigned_again = await async_client.get("/routes?unassigned_only=true")
        assert route_id in {r["route_id"] for r in unassigned_again.json()["items"]}

    @pytest.mark.asyncio
    async def test_assigning_driver_without_start_time_is_rejected(
        self,
        async_client: AsyncClient,
        test_route: Any,
        test_driver: Any,
    ) -> None:
        """PATCH with driver_id alone is a 400: generated routes have no start
        time, so the assigned-route invariant needs both fields in one request.
        This is what a driver-only PATCH from the admin UI hit in production."""
        # Read the id up front: the rejected PATCH rolls its session back, which
        # expires the fixture's attributes and turns a later read into a
        # lazy-load outside the async context.
        route_id = str(test_route.route_id)

        response = await async_client.patch(
            f"/routes/{route_id}",
            json={"driver_id": str(test_driver.driver_id)},
        )
        assert response.status_code == 400
        assert "start_time" in response.json()["detail"]

        # The route is untouched — no half-applied assignment.
        after = await async_client.get(f"/routes/{route_id}")
        assert after.json()["driver_id"] is None
        assert after.json()["start_time"] is None

    # NOTE: the GET /routes driver_id filter is ownership-scoped (a driver can
    # only see their own routes; admins may scope to any). Because that rule is
    # enforced by an auth dependency, it's exercised end-to-end against the real
    # auth stack in tests/test_auth_integration.py::TestGetRoutesDriverScoping
    # rather than here (this module bypasses auth).

    @pytest.mark.asyncio
    async def test_update_route_not_found(self, async_client: AsyncClient) -> None:
        """PATCH /routes/{id} returns 404 for an unknown route."""
        response = await async_client.patch(f"/routes/{uuid4()}", json={"name": "x"})
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_update_route_invalid_location_ids(
        self, async_client: AsyncClient, test_route: Any
    ) -> None:
        """PATCH /routes/{id} with unknown location_ids returns 400."""
        response = await async_client.patch(
            f"/routes/{test_route.route_id}",
            json={"location_ids": [str(uuid4())]},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_update_route_reroute_without_warehouse_coords(
        self,
        async_client: AsyncClient,
        test_route: Any,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Re-routing needs warehouse coords; when system settings exist but
        the warehouse coordinates aren't configured, it's a 503."""
        location_id = (
            await async_client.post(
                "/locations/",
                json={
                    **sample_location_data,
                    "location_group_id": str(test_location_group.location_group_id),
                },
            )
        ).json()["location_id"]
        response = await async_client.patch(
            f"/routes/{test_route.route_id}",
            json={"location_ids": [location_id]},
        )
        assert response.status_code == 503

    @pytest.mark.asyncio
    async def test_update_route_remove_all_stops(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route: Any,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """PATCH /routes/{id} with location_ids=[] deletes every stop and
        clears the geometry without calling the Routes API."""
        from unittest.mock import AsyncMock, patch

        from sqlmodel import select

        from app.models.route_stop import RouteStop
        from app.models.system_settings import SystemSettings

        settings = (
            (await test_session.execute(select(SystemSettings).limit(1)))
            .scalars()
            .one()
        )
        settings.warehouse_latitude = 43.65
        settings.warehouse_longitude = -79.38
        location_id = (
            await async_client.post(
                "/locations/",
                json={
                    **sample_location_data,
                    "location_group_id": str(test_location_group.location_group_id),
                },
            )
        ).json()["location_id"]
        test_session.add(
            RouteStop(
                route_id=test_route.route_id,
                location_id=UUID(location_id),
                stop_number=1,
            )
        )
        test_route.encoded_polyline = "abc"
        test_route.length = 12.5
        test_session.add(test_route)
        await test_session.commit()

        with patch(
            "app.services.implementations.route_service.fetch_route_polyline",
            new=AsyncMock(),
        ) as fetch:
            response = await async_client.patch(
                f"/routes/{test_route.route_id}", json={"location_ids": []}
            )

        assert response.status_code == 200
        fetch.assert_not_called()
        body = response.json()
        assert body["encoded_polyline"] is None
        assert body["length"] == 0
        remaining = (
            (
                await test_session.execute(
                    select(RouteStop).where(RouteStop.route_id == test_route.route_id)
                )
            )
            .scalars()
            .all()
        )
        assert remaining == []

    @pytest.mark.asyncio
    async def test_google_maps_link_route_not_found(
        self, async_client: AsyncClient
    ) -> None:
        """GET /routes/{id}/google-maps-link returns 404 for an unknown route."""
        response = await async_client.get(f"/routes/{uuid4()}/google-maps-link")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_google_maps_link_no_stops(
        self, async_client: AsyncClient, test_route: Any
    ) -> None:
        """GET /routes/{id}/google-maps-link returns 422 when the route has no
        stops."""
        response = await async_client.get(
            f"/routes/{test_route.route_id}/google-maps-link"
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_google_maps_link_unfrozen_uses_live_data(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route: Any,
        test_location_group: Any,
    ) -> None:
        """For an upcoming (unfrozen) route the link is built from the live
        Location rows and the live warehouse in SystemSettings."""
        from urllib.parse import quote

        from sqlmodel import select

        from app.models.system_settings import SystemSettings

        # A settings row already exists (autouse fixture); configure its
        # warehouse coordinates rather than inserting a second row.
        settings = (
            (await test_session.execute(select(SystemSettings).limit(1)))
            .scalars()
            .one()
        )
        settings.warehouse_location = "Depot"
        settings.warehouse_latitude = 43.65
        settings.warehouse_longitude = -79.38
        test_session.add(settings)
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Live Fam",
            contact_name="Live Fam",
            address="10 Live Ave",
            phone_primary="tel:+1-519-576-0003",
            delivery_type="Family",
            latitude=44.0,
            longitude=-79.0,
        )
        test_session.add(loc)
        await test_session.commit()
        await test_session.refresh(loc)
        test_session.add(
            RouteStop(
                route_id=test_route.route_id,
                location_id=loc.location_id,
                stop_number=1,
            )
        )
        await test_session.commit()

        response = await async_client.get(
            f"/routes/{test_route.route_id}/google-maps-link"
        )
        assert response.status_code == 200
        url = response.json()
        # Origin is the live warehouse; stop is the live address.
        assert "/dir/43.65,-79.38/" in url
        assert quote("10 Live Ave", safe="") in url

    @pytest.mark.asyncio
    async def test_google_maps_link_frozen_uses_snapshot(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route: Any,
        test_location_group: Any,
    ) -> None:
        """For a frozen route (RouteSnapshot present) the link reflects the
        snapshotted address/coords and the frozen warehouse origin — even after
        the live Location and warehouse have since been mutated."""
        from urllib.parse import quote

        from sqlmodel import select

        from app.models.route_snapshot import RouteSnapshot
        from app.models.system_settings import SystemSettings

        # Live warehouse and location as they are TODAY (post-delivery drift).
        settings = (
            (await test_session.execute(select(SystemSettings).limit(1)))
            .scalars()
            .one()
        )
        settings.warehouse_location = "New Depot"
        settings.warehouse_latitude = 1.0
        settings.warehouse_longitude = 1.0
        test_session.add(settings)
        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Moved Fam",
            contact_name="Moved Fam",
            address="999 New Address",
            phone_primary="tel:+1-519-576-2222",
            delivery_type="Family",
            latitude=2.0,
            longitude=2.0,
        )
        test_session.add(loc)
        await test_session.commit()
        await test_session.refresh(loc)

        stop = RouteStop(
            route_id=test_route.route_id,
            location_id=loc.location_id,
            stop_number=1,
        )
        test_session.add(stop)
        await test_session.commit()
        await test_session.refresh(stop)

        # Freeze: warehouse origin and the delivered address/coords as they
        # were at drive time.
        test_session.add_all(
            [
                RouteSnapshot(
                    route_id=test_route.route_id,
                    start_address="Old Depot",
                    start_latitude=43.65,
                    start_longitude=-79.38,
                ),
                RouteStopSnapshot(
                    route_stop_id=stop.route_stop_id,
                    address="123 Old Address",
                    contact_name="Old Fam",
                    phone_primary="tel:+1-519-576-2222",
                    num_children=3,
                    notes="",
                    latitude=44.0,
                    longitude=-79.0,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get(
            f"/routes/{test_route.route_id}/google-maps-link"
        )
        assert response.status_code == 200
        url = response.json()
        # Origin is the frozen warehouse, not the live (1.0, 1.0).
        assert "/dir/43.65,-79.38/" in url
        assert "/dir/1.0,1.0/" not in url
        # Stop reflects the snapshotted address, not the live one.
        assert quote("123 Old Address", safe="") in url
        assert quote("999 New Address", safe="") not in url

    @pytest.mark.asyncio
    async def test_google_maps_link_frozen_stop_without_snapshot_falls_back(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route: Any,
        test_location_group: Any,
    ) -> None:
        """A frozen route whose stop lacks a per-stop snapshot (e.g. the freeze
        job skipped it for missing coords) falls back to the live Location for
        that stop, while still using the RouteSnapshot origin."""
        from urllib.parse import quote

        from app.models.route_snapshot import RouteSnapshot

        loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Unsnapped Fam",
            contact_name="Unsnapped Fam",
            address="55 Fallback Rd",
            phone_primary="tel:+1-519-576-3333",
            delivery_type="Family",
            latitude=45.0,
            longitude=-80.0,
        )
        test_session.add(loc)
        await test_session.commit()
        await test_session.refresh(loc)

        test_session.add_all(
            [
                RouteStop(
                    route_id=test_route.route_id,
                    location_id=loc.location_id,
                    stop_number=1,
                ),
                RouteSnapshot(
                    route_id=test_route.route_id,
                    start_address="Depot",
                    start_latitude=43.65,
                    start_longitude=-79.38,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.get(
            f"/routes/{test_route.route_id}/google-maps-link"
        )
        assert response.status_code == 200
        url = response.json()
        assert "/dir/43.65,-79.38/" in url
        assert quote("55 Fallback Rd", safe="") in url

    @pytest.mark.asyncio
    async def test_suggested_driver_by_past_deliveries(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_route_group: Any,
        test_location_group: Any,
    ) -> None:
        """GET /routes/{id}/suggested-driver returns the active driver most
        familiar with the route's locations from past frozen deliveries."""

        from app.models.driver import Driver
        from app.models.route import Route
        from app.models.route_group import RouteGroup
        from app.models.route_snapshot import RouteSnapshot
        from app.models.user import User

        group_id = test_location_group.location_group_id

        loc_a = Location(
            location_group_id=group_id,
            name="Fam A",
            contact_name="Fam A",
            address="1 A St",
            phone_primary="tel:+1-519-576-0001",
            delivery_type="Family",
        )
        loc_b = Location(
            location_group_id=group_id,
            name="Fam B",
            contact_name="Fam B",
            address="2 B St",
            phone_primary="tel:+1-519-576-0002",
            delivery_type="Family",
        )
        user = User(
            first_name="Veteran",
            last_name="Driver",
            email="veteran@test.dev",
            auth_id="veteran-uid",
        )
        driver = Driver(
            user_id=user.user_id,
            phone="+12125551111",
            address="1 Depot Rd",
            license_plate="VET1",
            car_make_model="Toyota Corolla",
            active=True,
        )
        # The driver's past route lives in its own (earlier) group, so the
        # no-double-book exclusion doesn't remove them from the target group.
        past_group = RouteGroup(name="Past Day", drive_date=date(2020, 1, 1))
        test_session.add_all([loc_a, loc_b, user, driver, past_group])
        await test_session.commit()
        await test_session.refresh(loc_a)
        await test_session.refresh(loc_b)
        await test_session.refresh(driver)
        await test_session.refresh(past_group)

        # Past route driven by the driver, frozen (RouteSnapshot present),
        # visiting both locations.
        past = Route(
            name="Past",
            length=5.0,
            route_group_id=past_group.route_group_id,
            driver_id=driver.driver_id,
            start_time=time(8, 0),
        )
        test_session.add(past)
        await test_session.commit()
        await test_session.refresh(past)
        test_session.add_all(
            [
                RouteStop(
                    route_id=past.route_id,
                    location_id=loc_a.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=past.route_id,
                    location_id=loc_b.location_id,
                    stop_number=2,
                ),
                RouteSnapshot(
                    route_id=past.route_id,
                    start_address="Warehouse",
                    start_latitude=0.0,
                    start_longitude=0.0,
                ),
            ]
        )
        await test_session.commit()

        # Target route (in the fixture group) visiting location A.
        target = Route(
            name="Target",
            length=3.0,
            route_group_id=test_route_group.route_group_id,
        )
        test_session.add(target)
        await test_session.commit()
        await test_session.refresh(target)
        test_session.add(
            RouteStop(
                route_id=target.route_id, location_id=loc_a.location_id, stop_number=1
            )
        )
        await test_session.commit()

        resp = await async_client.get(
            f"/routes/{target.route_id}/suggested-driver",
            params={"route_group_id": str(test_route_group.route_group_id)},
        )
        assert resp.status_code == 200
        suggestion = resp.json()
        assert suggestion is not None
        assert suggestion["driver_id"] == str(driver.driver_id)
        assert suggestion["driver_name"] == "Veteran Driver"


class TestRouteStopConstraints:
    """DB-level uniqueness guards on route_stops."""

    @staticmethod
    def _make_location(test_location_group: Any, n: int) -> Location:
        return Location(
            location_group_id=test_location_group.location_group_id,
            name=f"Constraint Family {n}",
            contact_name=f"Constraint Family {n}",
            address=f"{n} Constraint St",
            phone_primary=f"tel:+1-519-576-{n:04d}",
            delivery_type="Family",
            in_roster=True,
        )

    @pytest.mark.asyncio
    async def test_duplicate_stop_number_rejected(
        self,
        test_session: AsyncSession,
        test_route: Any,
        test_location_group: Any,
    ) -> None:
        """Two stops with the same stop_number on one route violate
        UNIQUE(route_id, stop_number)."""
        from sqlalchemy.exc import IntegrityError

        loc_a = self._make_location(test_location_group, 1)
        loc_b = self._make_location(test_location_group, 2)
        test_session.add_all([loc_a, loc_b])
        await test_session.flush()

        test_session.add(
            RouteStop(
                route_id=test_route.route_id,
                location_id=loc_a.location_id,
                stop_number=1,
            )
        )
        await test_session.flush()

        test_session.add(
            RouteStop(
                route_id=test_route.route_id,
                location_id=loc_b.location_id,
                stop_number=1,  # duplicate position on the same route
            )
        )
        with pytest.raises(IntegrityError):
            await test_session.flush()
        await test_session.rollback()

    @pytest.mark.asyncio
    async def test_duplicate_location_rejected(
        self,
        test_session: AsyncSession,
        test_route: Any,
        test_location_group: Any,
    ) -> None:
        """The same location twice on one route violates
        UNIQUE(route_id, location_id) — a family can't be double-delivered
        within a single route."""
        from sqlalchemy.exc import IntegrityError

        loc = self._make_location(test_location_group, 3)
        test_session.add(loc)
        await test_session.flush()

        test_session.add(
            RouteStop(
                route_id=test_route.route_id,
                location_id=loc.location_id,
                stop_number=1,
            )
        )
        await test_session.flush()

        test_session.add(
            RouteStop(
                route_id=test_route.route_id,
                location_id=loc.location_id,  # same family again
                stop_number=2,
            )
        )
        with pytest.raises(IntegrityError):
            await test_session.flush()
        await test_session.rollback()


class TestRouteGroupRoutes:
    """Test suite for route group API routes."""

    @pytest.mark.asyncio
    async def test_get_route_groups_empty(self, async_client: AsyncClient) -> None:
        """Test GET /route-groups returns empty list when no route groups exist."""
        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        assert response.json()["items"] == []

    @pytest.mark.asyncio
    async def test_create_route_group(
        self, async_client: AsyncClient, sample_route_group_data: dict[str, Any]
    ) -> None:
        """Test POST /route-groups creates a new route group."""
        # Convert datetime to ISO format string
        data = sample_route_group_data.copy()
        data["drive_date"] = data["drive_date"].isoformat()

        response = await async_client.post("/route-groups", json=data)
        assert response.status_code == 201
        result = response.json()
        assert result["name"] == sample_route_group_data["name"]
        assert "route_group_id" in result

    @pytest.mark.asyncio
    async def test_create_route_group_has_no_delivery_type_until_it_has_stops(
        self, async_client: AsyncClient, sample_route_group_data: dict[str, Any]
    ) -> None:
        """Delivery type is derived from the group's stops, never stored.

        A freshly created group has no stops, so it reports None — and a
        delivery_type in the request body is not a field on the create model,
        so it cannot set one.
        """
        data = sample_route_group_data.copy()
        data["drive_date"] = data["drive_date"].isoformat()
        data["delivery_type"] = "School"

        response = await async_client.post("/route-groups", json=data)
        assert response.status_code == 201
        result = response.json()
        assert result["delivery_type"] is None

        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        created = next(
            rg
            for rg in response.json()["items"]
            if str(rg["route_group_id"]) == str(result["route_group_id"])
        )
        assert created["delivery_type"] is None

    @pytest.mark.asyncio
    async def test_get_route_groups_with_data(
        self, async_client: AsyncClient, test_route_group: Any
    ) -> None:
        """Test GET /route-groups returns list of route groups."""
        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        data = response.json()["items"]
        assert len(data) >= 1
        assert any(
            str(rg["route_group_id"]) == str(test_route_group.route_group_id)
            for rg in data
        )

    @pytest.mark.asyncio
    async def test_update_route_group(
        self, async_client: AsyncClient, test_route_group: Any
    ) -> None:
        """Test PATCH /route-groups/{route_group_id} updates a route group."""
        update_data = {"notes": "Updated notes for route group"}
        response = await async_client.patch(
            f"/route-groups/{test_route_group.route_group_id}", json=update_data
        )
        assert response.status_code == 200
        data = response.json()
        assert data["notes"] == "Updated notes for route group"

    @pytest.mark.asyncio
    async def test_update_route_group_not_found(
        self, async_client: AsyncClient
    ) -> None:
        """Test PATCH /route-groups/{route_group_id} returns 404 for non-existent route group."""
        fake_id = uuid4()
        update_data = {"notes": "Updated notes"}
        response = await async_client.patch(
            f"/route-groups/{fake_id}", json=update_data
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_duplicate_route_group_copies_routes_and_stops(
        self, async_client: AsyncClient, test_session: AsyncSession, test_driver: Any
    ) -> None:
        """POST /route-groups/{id}/duplicate creates a copied group with route lineage."""
        from sqlalchemy.orm import selectinload
        from sqlmodel import select

        loc_group = LocationGroup(name="Duplicate Locations", color="#123456", notes="")
        test_session.add(loc_group)
        await test_session.flush()

        loc_a = Location(
            location_group_id=loc_group.location_group_id,
            name="Location A",
            delivery_type="Family",
            contact_name="A",
            address="1 Main St",
            phone_primary="tel:+1-519-576-1106",
            num_children=2,
        )
        loc_b = Location(
            location_group_id=loc_group.location_group_id,
            name="Location B",
            delivery_type="Family",
            contact_name="B",
            address="2 Main St",
            phone_primary="tel:+1-519-576-1107",
            num_children=4,
        )
        test_session.add_all([loc_a, loc_b])

        route_group = RouteGroup(
            name="July 9 - Tuesday A",
            notes="original notes",
            drive_date=date(2026, 7, 9),
        )
        test_session.add(route_group)
        await test_session.flush()

        route_a = Route(
            name="Route A",
            notes="route notes",
            length=12.5,
            encoded_polyline="abc123",
            ends_at_warehouse=True,
            route_group_id=route_group.route_group_id,
            driver_id=test_driver.driver_id,
            start_time=time(8, 0),
        )
        route_b = Route(
            name="Route B",
            notes="second route notes",
            length=3.5,
            route_group_id=route_group.route_group_id,
        )
        test_session.add_all([route_a, route_b])
        await test_session.flush()

        test_session.add_all(
            [
                RouteStop(
                    route_id=route_a.route_id,
                    location_id=loc_a.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=route_a.route_id,
                    location_id=loc_b.location_id,
                    stop_number=2,
                ),
                RouteStop(
                    route_id=route_b.route_id,
                    location_id=loc_b.location_id,
                    stop_number=1,
                ),
                RouteSnapshot(
                    route_id=route_a.route_id,
                    start_address="Original Warehouse",
                    start_latitude=43.0,
                    start_longitude=-80.0,
                ),
            ]
        )
        await test_session.commit()

        # Copied to the next week: the same day would put every family on two
        # routes that day, which is refused.
        response = await async_client.post(
            f"/route-groups/{route_group.route_group_id}/duplicate",
            json={"drive_date": "2026-07-16"},
        )

        assert response.status_code == 201
        body = response.json()
        assert body["route_group_id"] != str(route_group.route_group_id)
        assert body["name"] == "Copy of July 9 - Tuesday A"
        assert body["notes"] == "original notes"
        assert body["num_routes"] == 2
        # Aggregate stats reflect the copied content: 2 distinct locations
        # (loc_b appears on both routes but counts once), boxes derived from
        # num_children (2 + 4 children at the default 2 children/box = 3
        # boxes), and route_a's driver carried over.
        assert body["num_locations"] == 2
        assert body["num_boxes"] == 3
        assert body["num_drivers_assigned"] == 1
        assert body["delivery_type"] == "Family"

        duplicated_group_id = body["route_group_id"]
        result = await test_session.execute(
            select(Route)
            .where(Route.route_group_id == UUID(duplicated_group_id))
            .options(selectinload(Route.route_stops))  # type: ignore[arg-type]
            .order_by(Route.name)
        )
        duplicated_routes = list(result.scalars().all())
        duplicated_route_a, duplicated_route_b = duplicated_routes
        assert duplicated_route_a.route_id != route_a.route_id
        assert duplicated_route_a.name == "Route A"
        assert duplicated_route_a.notes == "route notes"
        assert duplicated_route_a.length == 12.5
        assert duplicated_route_a.encoded_polyline == "abc123"
        assert duplicated_route_a.ends_at_warehouse is True
        assert duplicated_route_a.driver_id == test_driver.driver_id
        assert duplicated_route_a.cloned_from_route_id == route_a.route_id
        assert duplicated_route_a.note_chain_id is None
        assert (
            await test_session.get(RouteSnapshot, duplicated_route_a.route_id) is None
        )
        assert [
            (stop.location_id, stop.stop_number)
            for stop in sorted(
                duplicated_route_a.route_stops, key=lambda item: item.stop_number
            )
        ] == [(loc_a.location_id, 1), (loc_b.location_id, 2)]

        assert duplicated_route_b.route_id != route_b.route_id
        assert duplicated_route_b.name == "Route B"
        assert duplicated_route_b.notes == "second route notes"
        assert duplicated_route_b.length == 3.5
        assert duplicated_route_b.driver_id is None
        assert duplicated_route_b.cloned_from_route_id == route_b.route_id
        assert [
            (stop.location_id, stop.stop_number)
            for stop in duplicated_route_b.route_stops
        ] == [(loc_b.location_id, 1)]

        # PATCH on a group with content returns the same populated aggregates.
        patch_response = await async_client.patch(
            f"/route-groups/{duplicated_group_id}",
            json={"notes": "updated copy notes"},
        )
        assert patch_response.status_code == 200
        patch_body = patch_response.json()
        assert patch_body["notes"] == "updated copy notes"
        assert patch_body["num_routes"] == 2
        assert patch_body["num_locations"] == 2
        assert patch_body["num_boxes"] == 3
        assert patch_body["num_drivers_assigned"] == 1
        assert patch_body["delivery_type"] == "Family"

    @pytest.mark.asyncio
    async def test_duplicate_empty_route_group_truncates_copy_name(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """An empty route group can be duplicated and the copied name stays valid."""
        long_name = "A" * 255
        route_group = RouteGroup(
            name=long_name,
            notes="empty group",
            drive_date=date(2026, 7, 10),
        )
        test_session.add(route_group)
        await test_session.commit()

        response = await async_client.post(
            f"/route-groups/{route_group.route_group_id}/duplicate"
        )

        assert response.status_code == 201
        body = response.json()
        assert body["route_group_id"] != str(route_group.route_group_id)
        assert body["name"] == f"Copy of {long_name}"[:255]
        assert len(body["name"]) == 255
        assert body["num_routes"] == 0

    @pytest.mark.asyncio
    async def test_duplicate_route_group_with_overrides(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """The optional body overrides the copy's name and drive_date."""
        route_group = RouteGroup(
            name="Tuesday A - Cambridge North",
            notes="",
            drive_date=date(2026, 7, 9),
        )
        test_session.add(route_group)
        await test_session.commit()

        response = await async_client.post(
            f"/route-groups/{route_group.route_group_id}/duplicate",
            json={
                "name": "Tuesday A - Cambridge North (Copy)",
                "drive_date": "2026-07-16",
            },
        )

        assert response.status_code == 201
        body = response.json()
        assert body["route_group_id"] != str(route_group.route_group_id)
        assert body["name"] == "Tuesday A - Cambridge North (Copy)"
        assert body["drive_date"] == "2026-07-16"
        # The copy has no stops yet, so it has no delivery type to report.
        assert body["delivery_type"] is None

    @pytest.mark.asyncio
    async def test_duplicate_route_group_accepts_a_past_drive_date(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """A backdated copy is allowed, and immediately reads as COMPLETED.

        Deliberate: admins backfill deliveries that already happened, so the
        guard is a confirmation in the UI rather than a rejection here. The
        nightly freeze job will snapshot the copy into driver history, which
        is what that confirmation warns about.
        """
        route_group = RouteGroup(
            name="Tuesday A", notes="", drive_date=date(2026, 7, 9)
        )
        test_session.add(route_group)
        await test_session.commit()

        past = date.today() - timedelta(days=30)
        response = await async_client.post(
            f"/route-groups/{route_group.route_group_id}/duplicate",
            json={"drive_date": past.isoformat()},
        )

        assert response.status_code == 201
        body = response.json()
        assert body["drive_date"] == past.isoformat()
        assert body["status"] == RouteStatusEnum.COMPLETED.value

    @pytest.mark.asyncio
    async def test_duplicate_route_group_without_copying_drivers(
        self, async_client: AsyncClient, test_session: AsyncSession, test_driver: Any
    ) -> None:
        """copy_drivers=false leaves every copied route unassigned.

        The assigned route keeps its start_time, which the copy must too: a
        route may carry a start time with no driver, but not the reverse.
        """
        from sqlmodel import select

        route_group = RouteGroup(
            name="Tuesday A - Cambridge North",
            notes="",
            drive_date=date(2026, 7, 9),
        )
        test_session.add(route_group)
        await test_session.flush()

        test_session.add_all(
            [
                Route(
                    name="Assigned Route",
                    length=8.0,
                    route_group_id=route_group.route_group_id,
                    driver_id=test_driver.driver_id,
                    start_time=time(8, 30),
                ),
                Route(
                    name="Unassigned Route",
                    length=4.0,
                    route_group_id=route_group.route_group_id,
                ),
            ]
        )
        await test_session.commit()

        response = await async_client.post(
            f"/route-groups/{route_group.route_group_id}/duplicate",
            json={"name": "Cambridge North (Copy)", "copy_drivers": False},
        )

        assert response.status_code == 201
        body = response.json()
        assert body["num_routes"] == 2
        assert body["num_drivers_assigned"] == 0

        result = await test_session.execute(
            select(Route)
            .where(Route.route_group_id == UUID(body["route_group_id"]))
            .order_by(Route.name)
        )
        copied_assigned, copied_unassigned = list(result.scalars().all())
        assert copied_assigned.name == "Assigned Route"
        assert copied_assigned.driver_id is None
        assert copied_assigned.start_time == time(8, 30)
        assert copied_unassigned.driver_id is None

        # The original keeps its assignment — duplication never moves drivers.
        await test_session.refresh(route_group)
        original = await test_session.execute(
            select(Route).where(
                Route.route_group_id == route_group.route_group_id,
                Route.name == "Assigned Route",
            )
        )
        assert original.scalars().one().driver_id == test_driver.driver_id

    @pytest.mark.asyncio
    async def test_duplicate_route_group_copy_drivers_true_is_explicit_default(
        self, async_client: AsyncClient, test_session: AsyncSession, test_driver: Any
    ) -> None:
        """Passing copy_drivers=true matches the no-body default: drivers carry over."""
        route_group = RouteGroup(
            name="Thursday B", notes="", drive_date=date(2026, 7, 9)
        )
        test_session.add(route_group)
        await test_session.flush()
        test_session.add(
            Route(
                name="Assigned Route",
                length=8.0,
                route_group_id=route_group.route_group_id,
                driver_id=test_driver.driver_id,
                start_time=time(8, 30),
            )
        )
        await test_session.commit()

        response = await async_client.post(
            f"/route-groups/{route_group.route_group_id}/duplicate",
            json={"copy_drivers": True},
        )

        assert response.status_code == 201
        assert response.json()["num_drivers_assigned"] == 1

    @pytest.mark.asyncio
    async def test_duplicate_route_group_not_found(
        self, async_client: AsyncClient
    ) -> None:
        """POST /route-groups/{id}/duplicate returns 404 for a missing group."""
        response = await async_client.post(f"/route-groups/{uuid4()}/duplicate")

        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("individual", [True, False])
    async def test_delete_route_scope(
        self,
        async_client: AsyncClient,
        test_route: Route,
        test_route_group: RouteGroup,
        test_session: AsyncSession,
        test_location_group: LocationGroup,
        test_driver: Any,
        individual: bool,
    ) -> None:
        """Upcoming routes cascade to stops and preserve locations and job history."""
        drive_date = today_local() + timedelta(days=1)
        test_route_group.drive_date = drive_date
        test_route.driver_id = test_driver.driver_id
        test_route.start_time = time(9)
        other_group = RouteGroup(name="Other group", drive_date=drive_date)
        test_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Unrouted after deletion",
            delivery_type="Family",
            contact_name="Recipient",
            address="1 Main St",
            phone_primary="tel:+1-519-576-1108",
        )
        second_location = Location(
            location_group_id=test_location_group.location_group_id,
            name="Still routed",
            delivery_type="Family",
            contact_name="Recipient",
            address="3 Main St",
            phone_primary="tel:+1-519-576-1108",
        )
        test_session.add_all([other_group, test_location, second_location])
        await test_session.flush()

        other_route = Route(
            name="Retained route", length=5, route_group_id=other_group.route_group_id
        )
        test_session.add(other_route)
        await test_session.flush()

        stops = [
            RouteStop(
                route_id=test_route.route_id,
                location_id=test_location.location_id,
                stop_number=1,
            ),
            RouteStop(
                route_id=test_route.route_id,
                location_id=second_location.location_id,
                stop_number=2,
            ),
            RouteStop(
                route_id=other_route.route_id,
                location_id=second_location.location_id,
                stop_number=1,
            ),
        ]
        job = Job(
            route_group_id=test_route_group.route_group_id,
            progress=ProgressEnum.COMPLETED,
        )
        test_session.add_all([*stops, job])
        await test_session.commit()
        deleted_stop_ids = [stop.route_stop_id for stop in stops[:2]]

        url = (
            f"/routes/{test_route.route_id}"
            if individual
            else f"/route-groups/{test_route_group.route_group_id}"
        )
        preview = await async_client.get(f"{url}/deletion-impact")
        assert preview.status_code == 200
        assert preview.json() == {
            "name": test_route.name if individual else test_route_group.name,
            "drive_date": drive_date.isoformat(),
            "num_routes": 1,
            "num_stops": 2,
            "num_drivers": 1,
            "num_unrouted_locations": 1,
            "blocked_reason": None,
            "blocked_code": None,
        }
        response = await async_client.delete(url)
        assert response.status_code == 204
        assert (await async_client.delete(url)).status_code == 404
        assert (await async_client.get(f"{url}/deletion-impact")).status_code == 404
        saved_group = await test_session.get(
            RouteGroup, test_route_group.route_group_id, populate_existing=True
        )
        assert (saved_group is not None) == individual
        assert (
            await test_session.get(Route, test_route.route_id, populate_existing=True)
            is None
        )
        for stop_id in deleted_stop_ids:
            assert (
                await test_session.get(RouteStop, stop_id, populate_existing=True)
                is None
            )
        assert (
            await test_session.get(
                Location, test_location.location_id, populate_existing=True
            )
            is not None
        )
        assert (
            await test_session.get(
                RouteStop, stops[2].route_stop_id, populate_existing=True
            )
            is not None
        )
        await test_session.refresh(job)
        assert job.route_group_id == (
            test_route_group.route_group_id if individual else None
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("individual", [True, False])
    @pytest.mark.parametrize("frozen", [True, False])
    async def test_cannot_delete_route_history(
        self,
        async_client: AsyncClient,
        test_route: Route,
        test_route_group: RouteGroup,
        test_session: AsyncSession,
        individual: bool,
        frozen: bool,
    ) -> None:
        if frozen:
            test_route_group.drive_date = today_local() + timedelta(days=1)
            test_session.add(
                RouteSnapshot(
                    route_id=test_route.route_id,
                    start_address="Warehouse",
                    start_latitude=43,
                    start_longitude=-80,
                )
            )
        else:
            test_route_group.drive_date = today_local() - timedelta(days=1)
        await test_session.commit()
        route_id = test_route.route_id
        url = (
            f"/routes/{route_id}"
            if individual
            else f"/route-groups/{test_route_group.route_group_id}"
        )

        preview = await async_client.get(f"{url}/deletion-impact")
        assert preview.status_code == 200
        assert preview.json()["blocked_code"] == (
            "completed_route" if frozen else "past_date"
        )
        response = await async_client.delete(url)
        assert response.status_code == 409
        assert response.json()["detail"] == preview.json()["blocked_reason"]
        assert (
            await test_session.get(Route, route_id, populate_existing=True) is not None
        )
        if frozen:
            assert (
                await test_session.get(RouteSnapshot, route_id, populate_existing=True)
                is not None
            )

    @pytest.mark.asyncio
    async def test_get_route_groups_with_date_filter(
        self,
        async_client: AsyncClient,
        test_route_group: Any,  # noqa: ARG002
    ) -> None:
        """Test GET /route-groups with date filters."""
        start_date = date(2024, 1, 1).isoformat()
        end_date = date(2024, 12, 31).isoformat()

        response = await async_client.get(
            f"/route-groups?start_date={start_date}&end_date={end_date}"
        )
        assert response.status_code == 200
        data = response.json()["items"]
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_get_route_groups_search_by_name(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """GET /route-groups?search filters (case-insensitive) on the group name."""
        cambridge = RouteGroup(
            name="Tuesday A - Cambridge North",
            drive_date=date(2026, 7, 9),
        )
        elmira = RouteGroup(
            name="Wednesday B - Elmira",
            drive_date=date(2026, 7, 10),
        )
        test_session.add_all([cambridge, elmira])
        await test_session.commit()
        await test_session.refresh(cambridge)

        resp = await async_client.get("/route-groups", params={"search": "cambridge"})
        assert resp.status_code == 200
        assert {rg["route_group_id"] for rg in resp.json()["items"]} == {
            str(cambridge.route_group_id)
        }

    @pytest.mark.asyncio
    async def test_get_route_groups_paginates_after_filtering(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """Pages are drawn from the matches, not filtered after slicing.

        The ordering is by drive_date, so page 2 of a page_size=2 run over five
        groups holds the third and fourth oldest — and `total` counts every
        match rather than the page.
        """
        groups = [
            RouteGroup(name=f"Page Test {i}", drive_date=date(2026, 7, i))
            for i in range(1, 6)
        ]
        # A group the search excludes, to prove `total` reflects the filter.
        other = RouteGroup(name="Excluded", drive_date=date(2026, 7, 6))
        test_session.add_all([*groups, other])
        await test_session.commit()

        first = await async_client.get(
            "/route-groups", params={"search": "Page Test", "page": 1, "page_size": 2}
        )
        assert first.status_code == 200
        body = first.json()
        assert body["total"] == 5
        assert body["total_pages"] == 3
        assert [g["name"] for g in body["items"]] == ["Page Test 1", "Page Test 2"]

        second = await async_client.get(
            "/route-groups", params={"search": "Page Test", "page": 2, "page_size": 2}
        )
        assert second.status_code == 200
        assert [g["name"] for g in second.json()["items"]] == [
            "Page Test 3",
            "Page Test 4",
        ]

        last = await async_client.get(
            "/route-groups", params={"search": "Page Test", "page": 3, "page_size": 2}
        )
        assert [g["name"] for g in last.json()["items"]] == ["Page Test 5"]

    @pytest.mark.asyncio
    async def test_get_route_groups_pages_do_not_overlap_on_a_shared_date(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """Groups sharing a drive date still page without gaps or repeats.

        Ordering by drive_date alone leaves ties for the database to break, and
        it does not have to break them the same way twice — so a row could be
        served on two pages while another is served on none. Every group here
        shares one date, which is the normal case (a day's worth of routes), so
        the tie-break is the only thing deciding the order.
        """
        shared_date = date(2026, 8, 3)
        test_session.add_all(
            [
                RouteGroup(name=f"Tied {i:02d}", drive_date=shared_date)
                for i in range(1, 8)
            ]
        )
        await test_session.commit()

        seen: list[str] = []
        for page in (1, 2, 3):
            response = await async_client.get(
                "/route-groups",
                params={"search": "Tied", "page": page, "page_size": 3},
            )
            assert response.status_code == 200
            seen.extend(g["name"] for g in response.json()["items"])

        # Every group exactly once, and in the total order the tie-break defines.
        assert seen == [f"Tied {i:02d}" for i in range(1, 8)]

    @pytest.mark.asyncio
    async def test_get_route_groups_filters_by_driver_assignment_status(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_driver: Any,
    ) -> None:
        """Assigned = fully staffed; Unassigned = any gap or no routes.

        The key case: a partially-staffed group counts as Unassigned, not
        Assigned.
        """
        drive_date = date(2026, 8, 4)
        full = RouteGroup(name="Full Staff", drive_date=drive_date)
        partial = RouteGroup(name="Partial Staff", drive_date=drive_date)
        none_assigned = RouteGroup(name="No Staff", drive_date=drive_date)
        empty = RouteGroup(name="Empty Group", drive_date=drive_date)
        test_session.add_all([full, partial, none_assigned, empty])
        await test_session.flush()

        did = test_driver.driver_id
        test_session.add_all(
            [
                Route(
                    name="F1",
                    length=1.0,
                    route_group_id=full.route_group_id,
                    driver_id=did,
                    start_time=time(8, 0),
                ),
                Route(
                    name="F2",
                    length=1.0,
                    route_group_id=full.route_group_id,
                    driver_id=did,
                    start_time=time(8, 0),
                ),
                # partial: one staffed, one not
                Route(
                    name="P1",
                    length=1.0,
                    route_group_id=partial.route_group_id,
                    driver_id=did,
                    start_time=time(8, 0),
                ),
                Route(name="P2", length=1.0, route_group_id=partial.route_group_id),
                Route(
                    name="N1", length=1.0, route_group_id=none_assigned.route_group_id
                ),
            ]
        )
        await test_session.commit()

        assigned = await async_client.get(
            "/route-groups", params={"driver_assignment_status": "Assigned"}
        )
        assert assigned.status_code == 200
        assigned_ids = {rg["route_group_id"] for rg in assigned.json()["items"]}
        assert str(full.route_group_id) in assigned_ids
        # Partial, all-unassigned, and empty groups are NOT "Assigned".
        assert str(partial.route_group_id) not in assigned_ids
        assert str(none_assigned.route_group_id) not in assigned_ids
        assert str(empty.route_group_id) not in assigned_ids

        unassigned = await async_client.get(
            "/route-groups", params={"driver_assignment_status": "Unassigned"}
        )
        assert unassigned.status_code == 200
        unassigned_ids = {rg["route_group_id"] for rg in unassigned.json()["items"]}
        assert str(partial.route_group_id) in unassigned_ids
        assert str(none_assigned.route_group_id) in unassigned_ids
        assert str(empty.route_group_id) in unassigned_ids
        assert str(full.route_group_id) not in unassigned_ids

    @pytest.mark.asyncio
    async def test_get_route_groups_filters_by_delivery_type(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """A group matches a delivery type when a stop's location has it."""
        fam_loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Fam",
            contact_name="Fam",
            address="1 Fam St",
            phone_primary="tel:+1-519-576-0001",
            delivery_type="Family",
            num_children=2,
        )
        sch_loc = Location(
            location_group_id=test_location_group.location_group_id,
            name="Sch",
            contact_name="Sch",
            address="2 Sch St",
            phone_primary="tel:+1-519-576-0002",
            delivery_type="School",
            num_children=2,
        )
        test_session.add_all([fam_loc, sch_loc])
        await test_session.flush()
        drive_date = date(2026, 8, 5)
        fam_group = RouteGroup(name="Fam Group", drive_date=drive_date)
        sch_group = RouteGroup(name="Sch Group", drive_date=drive_date)
        test_session.add_all([fam_group, sch_group])
        await test_session.flush()
        fam_route = Route(
            name="FR", length=1.0, route_group_id=fam_group.route_group_id
        )
        sch_route = Route(
            name="SR", length=1.0, route_group_id=sch_group.route_group_id
        )
        test_session.add_all([fam_route, sch_route])
        await test_session.flush()
        test_session.add_all(
            [
                RouteStop(
                    route_id=fam_route.route_id,
                    location_id=fam_loc.location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=sch_route.route_id,
                    location_id=sch_loc.location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        resp = await async_client.get(
            "/route-groups", params={"delivery_type": "Family"}
        )
        assert resp.status_code == 200
        ids = {rg["route_group_id"] for rg in resp.json()["items"]}
        assert str(fam_group.route_group_id) in ids
        assert str(sch_group.route_group_id) not in ids

    @pytest.mark.asyncio
    async def test_get_route_groups_include_routes(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """GET /route-groups?include_routes=true returns each group's routes.

        Confirms the routes relationship loads without an async lazy-load 500
        and the routes payload is correctly populated.
        """
        rg = RouteGroup(name="RG", drive_date=date(2026, 6, 1))
        test_session.add(rg)
        await test_session.commit()
        await test_session.refresh(rg)

        # Route FKs to RouteGroup via route_group_id.
        route = Route(name="R1", length=5.0, route_group_id=rg.route_group_id)
        test_session.add(route)
        await test_session.commit()
        await test_session.refresh(route)

        response = await async_client.get("/route-groups?include_routes=true")
        assert response.status_code == 200
        group = next(
            g
            for g in response.json()["items"]
            if g["route_group_id"] == str(rg.route_group_id)
        )
        assert group["num_routes"] == 1
        assert [r["route_id"] for r in group["routes"]] == [str(route.route_id)]

    @pytest.mark.asyncio
    async def test_get_route_groups_include_routes_ordered_by_number(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """The embedded routes come back in route-number order."""
        rg = RouteGroup(name="Numbered", drive_date=date(2026, 6, 2))
        test_session.add(rg)
        await test_session.commit()
        await test_session.refresh(rg)

        names = [f"Route {n}" for n in (11, 2, 1, 10, 3)] + ["Spare van"]
        test_session.add_all(
            [
                Route(name=name, length=1.0, route_group_id=rg.route_group_id)
                for name in names
            ]
        )
        await test_session.commit()

        response = await async_client.get("/route-groups?include_routes=true")
        assert response.status_code == 200
        group = next(
            g
            for g in response.json()["items"]
            if g["route_group_id"] == str(rg.route_group_id)
        )
        assert [r["name"] for r in group["routes"]] == [
            "Route 1",
            "Route 2",
            "Route 3",
            "Route 10",
            "Route 11",
            "Spare van",
        ]

    @pytest.mark.asyncio
    async def test_get_route_groups_aggregate_defaults(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """A route group with no memberships returns zeroed aggregates and expected status."""
        rg = RouteGroup(name="Empty Group", drive_date=date(2020, 1, 1))
        test_session.add(rg)
        await test_session.commit()
        await test_session.refresh(rg)

        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        group = next(
            g
            for g in response.json()["items"]
            if g["route_group_id"] == str(rg.route_group_id)
        )
        assert group["num_locations"] == 0
        assert group["num_boxes"] == 0
        assert group["num_drivers_assigned"] == 0
        assert group["delivery_type"] is None
        assert group["status"] == "Completed"

    @pytest.mark.asyncio
    async def test_get_route_groups_delivery_type_school_year(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """A route group with school-linked stops returns delivery_type='School Year'."""
        loc_group = LocationGroup(name="Schools", color="#000000", notes="")
        test_session.add(loc_group)
        await test_session.flush()

        location = Location(
            location_group_id=loc_group.location_group_id,
            name="Central Elementary",
            delivery_type="School",
            contact_name="Jane",
            address="123 Main St",
            phone_primary="tel:+1-519-576-1110",
            num_children=10,
        )
        test_session.add(location)

        rg = RouteGroup(name="School Group", drive_date=date(2020, 3, 1))
        test_session.add(rg)
        await test_session.flush()

        route = Route(name="R1", length=5.0, route_group_id=rg.route_group_id)
        test_session.add(route)
        await test_session.flush()

        test_session.add(
            RouteStop(
                route_id=route.route_id, location_id=location.location_id, stop_number=1
            )
        )
        await test_session.commit()

        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        group = next(
            g
            for g in response.json()["items"]
            if g["route_group_id"] == str(rg.route_group_id)
        )
        assert group["delivery_type"] == "School"
        assert group["num_locations"] == 1

    @pytest.mark.asyncio
    async def test_get_route_groups_uses_location_delivery_type(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """Route group delivery type comes from its locations without hardcoded types."""
        loc_group = LocationGroup(name="Pantry Group", color="#000000", notes="")
        test_session.add(loc_group)
        await test_session.flush()

        location = Location(
            location_group_id=loc_group.location_group_id,
            name="Pantry Stop",
            delivery_type="Pantry",
            contact_name="Pantry Contact",
            address="123 Main St",
            phone_primary="tel:+1-519-576-1110",
            num_children=10,
        )
        test_session.add(location)

        rg = RouteGroup(name="Pantry Route Group", drive_date=date(2020, 3, 1))
        test_session.add(rg)
        await test_session.flush()

        route = Route(name="R1", length=5.0, route_group_id=rg.route_group_id)
        test_session.add(route)
        await test_session.flush()

        test_session.add(
            RouteStop(
                route_id=route.route_id,
                location_id=location.location_id,
                stop_number=1,
            )
        )
        await test_session.commit()

        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        group = next(
            g
            for g in response.json()["items"]
            if g["route_group_id"] == str(rg.route_group_id)
        )
        assert group["delivery_type"] == "Pantry"

    @pytest.mark.asyncio
    async def test_get_route_groups_rejects_unknown_delivery_type_filter(
        self, async_client: AsyncClient
    ) -> None:
        """GET /route-groups validates delivery_type filters against settings."""
        response = await async_client.get(
            "/route-groups", params={"delivery_type": "Unknown"}
        )

        assert response.status_code == 422
        assert "Unknown delivery_type" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_get_route_groups_num_boxes_arithmetic(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """num_boxes = sum(ceil(num_children / 2)) per location.
        3 children -> ceil(1.5) = 2, 5 children -> ceil(2.5) = 3, total = 5."""
        loc_group = LocationGroup(name="Boxes Test", color="#111111", notes="")
        test_session.add(loc_group)
        await test_session.flush()

        loc_a = Location(
            location_group_id=loc_group.location_group_id,
            name="Location A",
            delivery_type="Family",
            contact_name="A",
            address="1 St",
            phone_primary="tel:+1-519-576-1106",
            num_children=3,
        )
        loc_b = Location(
            location_group_id=loc_group.location_group_id,
            name="Location B",
            delivery_type="Family",
            contact_name="B",
            address="2 St",
            phone_primary="tel:+1-519-576-1107",
            num_children=5,
        )
        test_session.add_all([loc_a, loc_b])

        rg = RouteGroup(name="Boxes Group", drive_date=date(2020, 4, 1))
        test_session.add(rg)
        await test_session.flush()

        route = Route(name="R1", length=10.0, route_group_id=rg.route_group_id)
        test_session.add(route)
        await test_session.flush()

        test_session.add(
            RouteStop(
                route_id=route.route_id, location_id=loc_a.location_id, stop_number=1
            )
        )
        test_session.add(
            RouteStop(
                route_id=route.route_id, location_id=loc_b.location_id, stop_number=2
            )
        )
        await test_session.commit()

        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        group = next(
            g
            for g in response.json()["items"]
            if g["route_group_id"] == str(rg.route_group_id)
        )
        # ceil(3/2) + ceil(5/2) = 2 + 3 = 5
        assert group["num_boxes"] == 5
        assert group["num_locations"] == 2

    @pytest.mark.asyncio
    async def test_get_route_groups_status_today_is_upcoming(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """A route group whose drive_date is today reports status 'Upcoming'.

        drive_date is stored date-only and is computed here in the scheduler
        timezone to match the service's clock.
        """
        from zoneinfo import ZoneInfo

        from app.config import settings

        tz = ZoneInfo(settings.scheduler_timezone)
        today = datetime.now(tz).date()

        rg = RouteGroup(name="Today Group", drive_date=today)
        test_session.add(rg)
        await test_session.flush()

        route = Route(name="Today R1", length=5.0, route_group_id=rg.route_group_id)
        test_session.add(route)
        await test_session.commit()

        response = await async_client.get("/route-groups")
        assert response.status_code == 200
        group = next(
            g
            for g in response.json()["items"]
            if g["route_group_id"] == str(rg.route_group_id)
        )
        assert group["status"] == "Upcoming"

    @pytest.mark.asyncio
    async def test_get_route_groups_sort_by_status_spans_pages(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
    ) -> None:
        """sort_by applies before pagination, so page 1 holds the first row overall."""
        # Past first by date, so a page-only sort would leave it on page 1.
        test_session.add_all(
            [
                RouteGroup(name="Past", drive_date=date(2020, 1, 1)),
                RouteGroup(name="Future", drive_date=date(2099, 1, 1)),
            ]
        )
        await test_session.commit()

        async def statuses(order: str) -> list[str]:
            pages = [
                await async_client.get(
                    "/route-groups",
                    params={
                        "sort_by": "status",
                        "order": order,
                        "page": n,
                        "page_size": 1,
                    },
                )
                for n in (1, 2)
            ]
            return [p.json()["items"][0]["status"] for p in pages]

        assert await statuses("asc") == ["Completed", "Upcoming"]
        assert await statuses("desc") == ["Upcoming", "Completed"]

    @pytest.mark.asyncio
    async def test_get_route_groups_sort_by_delivery_type_puts_nulls_last(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        test_location_group: Any,
    ) -> None:
        """A group with no stops has no delivery type and sorts last both ways."""
        locs = [
            Location(
                location_group_id=test_location_group.location_group_id,
                name=dt,
                contact_name=dt,
                address=f"{i} {dt} St",
                phone_primary=f"tel:+1-519-576-000{i}",
                delivery_type=dt,
                num_children=2,
            )
            for i, dt in enumerate(["Family", "School"], start=1)
        ]
        groups = [
            RouteGroup(name=n, drive_date=date(2099, 1, 1))
            for n in ("SchGroup", "EmptyGroup", "FamGroup")
        ]
        test_session.add_all([*locs, *groups])
        await test_session.flush()
        routes = [
            Route(name="R", length=1.0, route_group_id=g.route_group_id)
            for g in (groups[0], groups[2])
        ]
        test_session.add_all(routes)
        await test_session.flush()
        test_session.add_all(
            [
                RouteStop(
                    route_id=routes[0].route_id,
                    location_id=locs[1].location_id,
                    stop_number=1,
                ),
                RouteStop(
                    route_id=routes[1].route_id,
                    location_id=locs[0].location_id,
                    stop_number=1,
                ),
            ]
        )
        await test_session.commit()

        async def types(order: str) -> list[str | None]:
            res = await async_client.get(
                "/route-groups", params={"sort_by": "delivery_type", "order": order}
            )
            assert res.status_code == 200
            return [r["delivery_type"] for r in res.json()["items"]]

        assert await types("asc") == ["Family", "School", None]
        assert await types("desc") == ["School", "Family", None]

    @pytest.mark.asyncio
    async def test_get_route_groups_rejects_unknown_sort_by(
        self, async_client: AsyncClient
    ) -> None:
        res = await async_client.get("/route-groups", params={"sort_by": "name"})
        assert res.status_code == 422


class TestNoteChainRoutes:
    """Test suite for note chain API routes."""

    @staticmethod
    async def _create_chain(session: Any) -> str:
        """Helper: create a NoteChain directly in DB, return its ID as string."""
        from app.models.note_chain import NoteChain

        chain = NoteChain(
            read_permission=NotePermission.ALL, write_permission=NotePermission.ALL
        )
        session.add(chain)
        await session.commit()
        await session.refresh(chain)
        return str(chain.note_chain_id)

    @pytest.mark.asyncio
    async def test_notes_crud_and_read_tracking(
        self, authed_async_client: AsyncClient, test_session: Any
    ) -> None:
        """Test note create, list, update, delete."""
        chain_id = await self._create_chain(test_session)

        # Create
        note_resp = await authed_async_client.post(
            f"/note-chains/{chain_id}/notes",
            json={"message": "Hello"},
        )
        assert note_resp.status_code == 201
        note_body = note_resp.json()
        note_id = note_body["note_id"]
        assert note_body["author_name"] is not None
        assert note_body["author_name"].strip() != ""

        # List notes
        list_resp = await authed_async_client.get(f"/note-chains/{chain_id}/notes")
        assert list_resp.status_code == 200
        assert len(list_resp.json()) == 1
        assert list_resp.json()[0]["author_name"] == note_body["author_name"]

        # Update
        patch_resp = await authed_async_client.patch(
            f"/note-chains/{chain_id}/notes/{note_id}",
            json={"message": "Edited"},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["message"] == "Edited"
        assert patch_resp.json()["author_name"] == note_body["author_name"]

        # Delete
        delete_note_resp = await authed_async_client.delete(
            f"/note-chains/{chain_id}/notes/{note_id}"
        )
        assert delete_note_resp.status_code == 204

    @pytest.mark.asyncio
    async def test_list_notes_includes_mixed_author_names(
        self, authed_async_client: AsyncClient, test_session: Any
    ) -> None:
        """GET /note-chains/{id}/notes returns each author's real name.

        Mirrors seeded All Stops data where a location chain has notes from
        more than one person (admin + driver).
        """
        from app.models.note import Note
        from app.models.user import User

        chain_id = await self._create_chain(test_session)

        other_author = User(
            first_name="Casey",
            last_name="Driver",
            email="casey.driver@example.com",
            role="driver",
            auth_id="auth-casey-driver",
        )
        test_session.add(other_author)
        await test_session.flush()

        # One note from the authed admin (created via API)...
        mine = await authed_async_client.post(
            f"/note-chains/{chain_id}/notes",
            json={"message": "Left boxes by the door"},
        )
        assert mine.status_code == 201

        # ...and one from a different seeded-style author.
        other_note = Note(
            note_chain_id=UUID(chain_id),
            user_id=other_author.user_id,
            message="Gate code is 4821",
            is_system=False,
        )
        test_session.add(other_note)
        await test_session.commit()

        list_resp = await authed_async_client.get(f"/note-chains/{chain_id}/notes")
        assert list_resp.status_code == 200
        notes = list_resp.json()
        assert len(notes) == 2

        by_message = {note["message"]: note for note in notes}
        assert (
            by_message["Left boxes by the door"]["author_name"]
            == mine.json()["author_name"]
        )
        assert by_message["Gate code is 4821"]["author_name"] == "Casey Driver"
        assert (
            by_message["Left boxes by the door"]["author_name"]
            != by_message["Gate code is 4821"]["author_name"]
        )

    @pytest.mark.asyncio
    async def test_get_note_chain(
        self, authed_async_client: AsyncClient, test_session: Any
    ) -> None:
        """GET /note-chains/{id} returns the chain for a permitted user."""
        chain_id = await self._create_chain(test_session)
        response = await authed_async_client.get(f"/note-chains/{chain_id}")
        assert response.status_code == 200
        assert response.json()["note_chain_id"] == chain_id

    @pytest.mark.asyncio
    async def test_delete_note_chain(
        self, authed_async_client: AsyncClient, test_session: Any
    ) -> None:
        """DELETE /note-chains/{id} removes the chain (and its notes)."""
        chain_id = await self._create_chain(test_session)
        # Seed a note so the cascade is exercised
        await authed_async_client.post(
            f"/note-chains/{chain_id}/notes", json={"message": "n"}
        )

        response = await authed_async_client.delete(f"/note-chains/{chain_id}")
        assert response.status_code == 204

        get_response = await authed_async_client.get(f"/note-chains/{chain_id}")
        assert get_response.status_code == 404


class TestNoteFeedRoutes:
    """Test suite for cross-location note feed routes."""

    @staticmethod
    async def _seed_location_note(
        session: AsyncSession,
        *,
        location_name: str,
        message: str,
        user: Any = None,
        created_at: datetime,
    ) -> None:
        from app.models.note import Note
        from app.models.note_chain import NoteChain

        group = LocationGroup(name=f"{location_name} Group", color="#000000", notes="")
        chain = NoteChain(
            read_permission=NotePermission.ALL, write_permission=NotePermission.ALL
        )
        session.add_all([group, chain])
        await session.flush()

        location = Location(
            location_group_id=group.location_group_id,
            name=location_name,
            contact_name=location_name,
            address=f"{location_name} Address",
            phone_primary="tel:+1-519-576-1110",
            delivery_type="Family",
            note_chain_id=chain.note_chain_id,
        )
        note = Note(
            note_chain_id=chain.note_chain_id,
            user_id=user.user_id if user is not None else None,
            message=message,
            is_system=user is None,
            created_at=created_at,
            updated_at=created_at,
        )
        session.add_all([location, note])
        await session.commit()

    @pytest.mark.asyncio
    async def test_get_notes_feed_recent_page_size(
        self,
        authed_async_client: AsyncClient,
        test_session: AsyncSession,
        test_admin_user: Any,
    ) -> None:
        await self._seed_location_note(
            test_session,
            location_name="Beta Family",
            message="Older note",
            user=test_admin_user,
            created_at=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
        )
        await self._seed_location_note(
            test_session,
            location_name="Alpha Family",
            message="Newer note",
            user=test_admin_user,
            created_at=datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc),
        )

        response = await authed_async_client.get("/notes?page_size=1&sort=recent")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 2
        assert body["page"] == 1
        assert body["page_size"] == 1
        assert [item["message"] for item in body["items"]] == ["Newer note"]
        assert body["items"][0]["location_name"] == "Alpha Family"
        assert body["items"][0]["author_name"] == "Admin User"

    @pytest.mark.asyncio
    async def test_get_notes_feed_rejects_invalid_sort(
        self, authed_async_client: AsyncClient
    ) -> None:
        response = await authed_async_client.get("/notes?sort=not-a-sort")

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_get_notes_feed_authorless_note_has_null_author_name(
        self,
        authed_async_client: AsyncClient,
        test_session: AsyncSession,
    ) -> None:
        # System notes have no author (user_id is None). The feed's outer join
        # to User must surface author_name as null, not " " (Postgres concat
        # coerces NULL args to empty strings, so it must be guarded explicitly).
        await self._seed_location_note(
            test_session,
            location_name="System Family",
            message="Automated note",
            user=None,
            created_at=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
        )

        response = await authed_async_client.get("/notes?sort=recent")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["message"] == "Automated note"
        assert item["author_name"] is None
        assert item["author_role"] is None

    @pytest.mark.asyncio
    async def test_get_notes_feed_supports_sorting_and_pagination(
        self,
        authed_async_client: AsyncClient,
        test_session: AsyncSession,
        test_admin_user: Any,
    ) -> None:
        from app.models.user import User

        driver_user = User(
            first_name="Zara",
            last_name="Driver",
            email="zara.driver@example.com",
            auth_id=None,
            role="driver",
        )
        test_session.add(driver_user)
        await test_session.commit()
        await test_session.refresh(driver_user)

        await self._seed_location_note(
            test_session,
            location_name="Charlie Location",
            message="Admin middle",
            user=test_admin_user,
            created_at=datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc),
        )
        await self._seed_location_note(
            test_session,
            location_name="Alpha Location",
            message="Driver newest",
            user=driver_user,
            created_at=datetime(2026, 1, 3, 9, 0, tzinfo=timezone.utc),
        )
        await self._seed_location_note(
            test_session,
            location_name="Bravo Location",
            message="Admin oldest",
            user=test_admin_user,
            created_at=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
        )

        oldest_response = await authed_async_client.get("/notes?sort=oldest")
        location_response = await authed_async_client.get("/notes?sort=location")
        driver_response = await authed_async_client.get("/notes?sort=driver")
        page_response = await authed_async_client.get(
            "/notes?page=2&page_size=1&sort=recent"
        )

        assert oldest_response.status_code == 200
        assert [item["message"] for item in oldest_response.json()["items"]] == [
            "Admin oldest",
            "Admin middle",
            "Driver newest",
        ]

        assert location_response.status_code == 200
        assert [
            item["location_name"] for item in location_response.json()["items"]
        ] == [
            "Alpha Location",
            "Bravo Location",
            "Charlie Location",
        ]

        assert driver_response.status_code == 200
        assert [item["author_name"] for item in driver_response.json()["items"]] == [
            "Zara Driver",
            "Admin User",
            "Admin User",
        ]

        assert page_response.status_code == 200
        page_body = page_response.json()
        assert page_body["total"] == 3
        assert page_body["page"] == 2
        assert page_body["page_size"] == 1
        assert page_body["items"][0]["message"] == "Admin middle"

    @pytest.mark.asyncio
    async def test_search_applies_before_pagination(
        self,
        authed_async_client: AsyncClient,
        test_session: AsyncSession,
        test_admin_user: Any,
    ) -> None:
        await self._seed_location_note(
            test_session,
            location_name="Waterloo School",
            message="Use the SIDE DOOR",
            user=test_admin_user,
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await self._seed_location_note(
            test_session,
            location_name="Other School",
            message="Call reception",
            user=test_admin_user,
            created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        for search in [
            "side door",
            "waterloo",
            "Waterloo School Group",
            "Waterloo School Address",
        ]:
            response = await authed_async_client.get(
                "/notes", params={"search": search, "page_size": 1}
            )
            assert response.status_code == 200
            assert response.json()["total"] == 1
            assert response.json()["items"][0]["location_name"] == "Waterloo School"
        response = await authed_async_client.get(
            "/notes", params={"search": "Admin User"}
        )
        assert response.json()["total"] == 2

    @pytest.mark.asyncio
    async def test_unread_is_per_admin_and_edited_notes_become_unread(
        self,
        authed_async_client: AsyncClient,
        test_session: AsyncSession,
        test_admin_user: Any,
        client_with_overrides: Any,
    ) -> None:
        from sqlmodel import select

        from app.dependencies.auth import get_current_database_user_id
        from app.models.note import Note
        from app.models.note_read_receipt import NoteReadReceipt
        from app.models.user import User

        await self._seed_location_note(
            test_session,
            location_name="Older",
            message="First",
            user=test_admin_user,
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await self._seed_location_note(
            test_session,
            location_name="Newer",
            message="Second",
            user=test_admin_user,
            created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        response = await authed_async_client.get("/notes?sort=unread")
        newest = response.json()["items"][0]
        assert newest["author_email"] == test_admin_user.email
        assert all(not item["is_read"] for item in response.json()["items"])
        for _ in range(2):
            assert (
                await authed_async_client.post(f"/notes/{newest['note_id']}/read")
            ).status_code == 204
        response = await authed_async_client.get("/notes?sort=unread")
        assert [item["is_read"] for item in response.json()["items"]] == [False, True]
        receipts = (await test_session.execute(select(NoteReadReceipt))).scalars().all()
        assert len(receipts) == 1
        other = User(
            first_name="Other",
            last_name="Admin",
            email="other-admin@example.com",
            auth_id=None,
            role="admin",
        )
        test_session.add(other)
        await test_session.commit()
        other_client = await client_with_overrides(
            {get_current_database_user_id: lambda: other.user_id}
        )
        assert all(
            not item["is_read"]
            for item in (await other_client.get("/notes?sort=unread")).json()["items"]
        )
        note = await test_session.get(Note, UUID(newest["note_id"]))
        assert note is not None
        note.updated_at = datetime(2099, 1, 1, tzinfo=timezone.utc)
        await test_session.commit()
        assert all(
            not item["is_read"]
            for item in (await authed_async_client.get("/notes?sort=unread")).json()[
                "items"
            ]
        )

    @pytest.mark.asyncio
    async def test_mark_read_rejects_non_location_notes(
        self,
        authed_async_client: AsyncClient,
        test_session: AsyncSession,
        test_admin_user: Any,
    ) -> None:
        from app.models.note import Note
        from app.models.note_chain import NoteChain

        chain = NoteChain()
        test_session.add(chain)
        await test_session.flush()
        note = Note(
            note_chain_id=chain.note_chain_id,
            user_id=test_admin_user.user_id,
            message="Private driver note",
        )
        test_session.add(note)
        await test_session.commit()
        assert (
            await authed_async_client.post(f"/notes/{note.note_id}/read")
        ).status_code == 404

    @pytest.mark.asyncio
    async def test_feed_and_read_receipts_require_admin(
        self, client_with_overrides: Any, test_admin_user: Any
    ) -> None:
        from fastapi import HTTPException

        from app.dependencies.auth import get_current_database_user_id, require_admin

        def deny() -> None:
            raise HTTPException(status_code=403, detail="Admin access required")

        client = await client_with_overrides(
            {
                require_admin: deny,
                get_current_database_user_id: lambda: test_admin_user.user_id,
            }
        )
        assert (await client.get("/notes")).status_code == 403
        assert (await client.post(f"/notes/{uuid4()}/read")).status_code == 403


class TestValidationErrors:
    """Test suite for validation error handling across routes."""

    @pytest.mark.asyncio
    async def test_create_driver_invalid_phone(self, async_client: AsyncClient) -> None:
        """Test POST /drivers with invalid phone number returns validation error."""
        invalid_data = {
            "first_name": "Test",
            "last_name": "Driver",
            "email": "test@example.com",
            "phone": "invalid-phone",  # Invalid phone format
            "address": "123 Main St",
            "license_plate": "ABC123",
            "car_make_model": "Toyota Camry",
        }
        response = await async_client.post(
            "/drivers/initialize",
            json=invalid_data,
            headers={"Authorization": "Bearer test-token"},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_create_location_missing_required_fields(
        self, async_client: AsyncClient
    ) -> None:
        """Test POST /locations with missing required fields returns validation error."""
        invalid_data = {
            "contact_name": "Jane Smith",
            # Missing: address, phone_primary, longitude, latitude, halal
        }
        response = await async_client.post("/locations/", json=invalid_data)
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_create_route_group_invalid_date(
        self, async_client: AsyncClient
    ) -> None:
        """Test POST /route-groups with invalid date format returns validation error."""
        invalid_data = {
            "name": "Test Route Group",
            "notes": "Test notes",
            "drive_date": "not-a-date",  # Invalid date format
        }
        response = await async_client.post("/route-groups", json=invalid_data)
        assert response.status_code == 422


class TestAnnouncementRoutes:
    """Test suite for announcement API routes."""

    @pytest.mark.asyncio
    async def test_get_announcements_empty(
        self, authed_async_client: AsyncClient
    ) -> None:
        """Test GET /announcements returns empty list when none exist."""
        response = await authed_async_client.get("/announcements/")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    async def test_create_announcement(
        self,
        authed_async_client: AsyncClient,
        test_admin_user: Any,
        sample_announcement_data: dict[str, Any],
    ) -> None:
        """Test POST /announcements creates a new announcement."""
        response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        assert response.status_code == 201
        data = response.json()
        assert data["subject"] == sample_announcement_data["subject"]
        assert data["message"] == sample_announcement_data["message"]
        assert data["user_id"] == str(test_admin_user.user_id)
        assert "announcement_id" in data
        assert "created_at" in data

    @pytest.mark.asyncio
    async def test_get_announcement_by_id(
        self,
        authed_async_client: AsyncClient,
        sample_announcement_data: dict[str, Any],
    ) -> None:
        """Test GET /announcements/{id} returns the announcement."""
        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.get(f"/announcements/{announcement_id}")
        assert response.status_code == 200
        assert response.json()["subject"] == sample_announcement_data["subject"]

    @pytest.mark.asyncio
    async def test_get_announcement_not_found(self, async_client: AsyncClient) -> None:
        """Test GET /announcements/{id} returns 404 for nonexistent ID."""
        fake_id = uuid4()
        response = await async_client.get(f"/announcements/{fake_id}")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_update_announcement(
        self,
        authed_async_client: AsyncClient,
        sample_announcement_data: dict[str, Any],
    ) -> None:
        """Test PUT /announcements/{id} updates the announcement."""
        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        update_data = {"subject": "Updated Subject"}
        response = await authed_async_client.put(
            f"/announcements/{announcement_id}", json=update_data
        )
        assert response.status_code == 200
        data = response.json()
        assert data["subject"] == "Updated Subject"
        assert data["message"] == sample_announcement_data["message"]
        assert data["updated_at"] is not None
        assert data["updated_at"] != data["created_at"]

    @pytest.mark.asyncio
    async def test_delete_announcement(
        self,
        authed_async_client: AsyncClient,
        sample_announcement_data: dict[str, Any],
    ) -> None:
        """Test DELETE /announcements/{id} removes the announcement."""
        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.delete(f"/announcements/{announcement_id}")
        assert response.status_code == 204

        get_response = await authed_async_client.get(
            f"/announcements/{announcement_id}"
        )
        assert get_response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_announcement_not_found(
        self, authed_async_client: AsyncClient
    ) -> None:
        """Test DELETE /announcements/{id} returns 404 for nonexistent ID."""
        fake_id = uuid4()
        response = await authed_async_client.delete(f"/announcements/{fake_id}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_send_announcement_email(
        self,
        authed_async_client: AsyncClient,
        test_driver: Any,
        sample_announcement_data: dict[str, Any],
        mocker: Any,
    ) -> None:
        """POST /announcements/{id}/email notifies active drivers."""
        mocker.patch(
            "app.services.implementations.email_dispatcher.EmailDispatcher.dispatch",
            new_callable=mocker.AsyncMock,
        )

        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.post(
            f"/announcements/{announcement_id}/email",
            json={"audiences": ["driver"]},
        )
        assert response.status_code == 200
        assert response.json() == {"sent": 1, "failed": 0}
        assert test_driver.user_id is not None

    @staticmethod
    async def _add_admin(session: Any, email: str) -> Any:
        """An admin the recipient query can actually find.

        Deliberately creates only a ``users`` row with ``role="admin"`` and no
        ``admin_info``: nothing outside the seed script writes that table, so
        this is the shape a real admin has. The audience query must match on
        role for this user to be reachable.
        """
        from app.models.user import User

        user = User(
            first_name="Second",
            last_name="Admin",
            email=email,
            auth_id=f"auth-{email}",
            role="admin",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user

    @pytest.mark.asyncio
    async def test_send_announcement_email_rejects_empty_audience(
        self,
        authed_async_client: AsyncClient,
        sample_announcement_data: dict[str, Any],
        mocker: Any,
    ) -> None:
        """An empty audience list is a malformed request, not a silent no-op.

        Choosing nobody is expressed by not calling this endpoint at all, so
        an empty list can only be a caller bug -- worth a 422 rather than a
        200 that emails no one.
        """
        dispatch = mocker.patch(
            "app.services.implementations.email_dispatcher.EmailDispatcher.dispatch",
            new_callable=mocker.AsyncMock,
        )

        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.post(
            f"/announcements/{announcement_id}/email",
            json={"audiences": []},
        )

        assert response.status_code == 422
        dispatch.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_announcement_email_reaches_both_audiences(
        self,
        authed_async_client: AsyncClient,
        test_session: Any,
        test_driver: Any,
        sample_announcement_data: dict[str, Any],
        mocker: Any,
    ) -> None:
        """Picking both roles reaches drivers and admins in one send."""
        dispatch = mocker.patch(
            "app.services.implementations.email_dispatcher.EmailDispatcher.dispatch",
            new_callable=mocker.AsyncMock,
        )
        admin_user = await self._add_admin(test_session, "both.admin@food4kids.org")

        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.post(
            f"/announcements/{announcement_id}/email",
            json={"audiences": ["driver", "admin"]},
        )

        assert response.status_code == 200
        assert response.json() == {"sent": 2, "failed": 0}

        from app.models.user import User

        driver_user = await test_session.get(User, test_driver.user_id)
        recipients = {call.kwargs["to"] for call in dispatch.call_args_list}
        assert recipients == {driver_user.email, admin_user.email}

    @pytest.mark.asyncio
    async def test_send_announcement_email_reaches_admins_only(
        self,
        authed_async_client: AsyncClient,
        test_session: Any,
        test_driver: Any,
        sample_announcement_data: dict[str, Any],
        mocker: Any,
    ) -> None:
        """With only the admin audience on, drivers get nothing and admins do."""
        dispatch = mocker.patch(
            "app.services.implementations.email_dispatcher.EmailDispatcher.dispatch",
            new_callable=mocker.AsyncMock,
        )
        admin_user = await self._add_admin(test_session, "second.admin@food4kids.org")

        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.post(
            f"/announcements/{announcement_id}/email",
            json={"audiences": ["admin"]},
        )

        assert response.status_code == 200
        assert response.json() == {"sent": 1, "failed": 0}
        recipients = {call.kwargs["to"] for call in dispatch.call_args_list}
        assert recipients == {admin_user.email}
        # The driver exists and is active -- the chosen audience is the only
        # reason they were left out.
        from app.models.user import User

        driver_user = await test_session.get(User, test_driver.user_id)
        assert driver_user.email not in recipients
        # The admin board, not the driver one.
        urls = {
            call.kwargs["context"]["Announcement_URL"]
            for call in dispatch.call_args_list
        }
        assert all(url.endswith("/admin/home") for url in urls)

    @pytest.mark.asyncio
    async def test_send_announcement_email_deduplicates_dual_role_user(
        self,
        authed_async_client: AsyncClient,
        test_session: Any,
        test_driver: Any,
        sample_announcement_data: dict[str, Any],
        mocker: Any,
    ) -> None:
        """A user who is both a driver and an admin is emailed once.

        Nothing stops a user with role="admin" from also owning a `drivers`
        row, and the two audience queries run independently -- so without
        deduplication this user would get one email per audience.
        """
        from app.models.user import User

        dispatch = mocker.patch(
            "app.services.implementations.email_dispatcher.EmailDispatcher.dispatch",
            new_callable=mocker.AsyncMock,
        )
        # Promote the active driver to also be an admin. Admins are matched on
        # role, so this user now satisfies both queries: the driver join and
        # the role filter.
        dual_role = await test_session.get(User, test_driver.user_id)
        dual_role.role = "admin"
        test_session.add(dual_role)
        await test_session.commit()

        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.post(
            f"/announcements/{announcement_id}/email",
            json={"audiences": ["driver", "admin"]},
        )

        assert response.status_code == 200
        assert response.json() == {"sent": 1, "failed": 0}

        dual_role_user = await test_session.get(User, test_driver.user_id)
        sends = [
            call
            for call in dispatch.call_args_list
            if call.kwargs["to"] == dual_role_user.email
        ]
        assert len(sends) == 1
        assert sends[0].kwargs["context"]["Announcement_URL"].endswith("/admin/home")

    @pytest.mark.asyncio
    async def test_send_announcement_email_skips_the_author(
        self,
        authed_async_client: AsyncClient,
        test_session: Any,
        test_admin_user: Any,
        sample_announcement_data: dict[str, Any],
        mocker: Any,
    ) -> None:
        """The admin who posted it is not mailed their own announcement."""
        from app.models.admin import Admin

        dispatch = mocker.patch(
            "app.services.implementations.email_dispatcher.EmailDispatcher.dispatch",
            new_callable=mocker.AsyncMock,
        )
        # Make the author discoverable by the admin audience query, so the only
        # thing keeping them out of the recipient list is the author check.
        test_session.add(
            Admin(user_id=test_admin_user.user_id, admin_phone="+15195763443")
        )
        await test_session.commit()
        other_admin = await self._add_admin(test_session, "third.admin@food4kids.org")

        create_response = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        announcement_id = create_response.json()["announcement_id"]

        response = await authed_async_client.post(
            f"/announcements/{announcement_id}/email",
            json={"audiences": ["admin"]},
        )

        assert response.status_code == 200
        recipients = {call.kwargs["to"] for call in dispatch.call_args_list}
        assert recipients == {other_admin.email}
        assert test_admin_user.email not in recipients


class TestJobRoutes:
    """Test suite for job API routes."""

    @pytest.mark.asyncio
    async def test_get_job_not_found(self, async_client: AsyncClient) -> None:
        """GET /jobs/{id} returns 404 (not 500) for an unknown job.

        Regression: the 404 HTTPException was raised inside a try whose bare
        `except Exception` swallowed it and rewrapped it as a 500.
        """
        response = await async_client.get(f"/jobs/{uuid4()}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_get_job(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """GET /jobs/{id} returns the job."""
        from app.models.job import Job

        job = Job()
        test_session.add(job)
        await test_session.commit()
        await test_session.refresh(job)

        response = await async_client.get(f"/jobs/{job.job_id}")
        assert response.status_code == 200
        assert response.json()["job_id"] == str(job.job_id)

    @pytest.mark.asyncio
    async def test_get_jobs_empty(self, async_client: AsyncClient) -> None:
        """GET /jobs returns an empty list when none exist."""
        response = await async_client.get("/jobs/")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    async def test_get_jobs_with_data(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """GET /jobs returns created jobs."""
        from app.models.job import Job

        job = Job()
        test_session.add(job)
        await test_session.commit()
        await test_session.refresh(job)

        response = await async_client.get("/jobs/")
        assert response.status_code == 200
        ids = [j["job_id"] for j in response.json()]
        assert str(job.job_id) in ids

    @pytest.mark.asyncio
    async def test_generate_job(self, client_with_overrides: Any) -> None:
        """POST /jobs/generate enqueues a job and returns its id (202).

        The job service is faked so the test doesn't kick off real
        route-generation/scheduler work.
        """
        from app.routers.job_routes import get_job_service

        job_id = uuid4()

        class _FakeJobService:
            async def generate_job(self, _req: Any = None) -> Any:
                return job_id

            async def enqueue(self, _job_id: Any) -> None:
                return None

        client = await client_with_overrides({get_job_service: _FakeJobService})
        body = {
            "location_group": {"name": "Group", "color": "#FF5733", "notes": ""},
            "settings": {
                "route_start_time": "2026-06-01T08:00:00",
                "num_routes": 2,
                "max_boxes_per_driver": 10,
                "children_per_box": 2,
                "service_time_minutes": 3,
            },
        }
        response = await client.post("/jobs/generate", json=body)
        assert response.status_code == 202
        assert response.json()["job_id"] == str(job_id)

    @pytest.mark.asyncio
    async def test_generate_job_persists_input_payload(
        self, test_session: AsyncSession
    ) -> None:
        """JobService.generate_job stores the request so a worker can replay it later."""
        from app.schemas.route_generation import (
            RouteGenerationGroupInput,
            RouteGenerationSettings,
        )
        from app.services.implementations.job_service import JobService

        req = RouteGenerationGroupInput(
            location_group=LocationGroup(name="Group", color="#FF5733"),
            settings=RouteGenerationSettings(
                route_start_time=datetime(2026, 6, 1, 8, 0),
                num_routes=2,
                max_boxes_per_driver=10,
                children_per_box=2,
                service_time_minutes=3,
            ),
        )

        service = JobService(logger=MagicMock(), session=test_session)
        job_id = await service.generate_job(req)

        job = await service.get_job(job_id)
        assert job is not None
        assert job.input_payload is not None

        rehydrated = RouteGenerationGroupInput.model_validate(job.input_payload)
        assert rehydrated.location_group.name == "Group"
        assert rehydrated.settings.num_routes == 2

    @pytest.mark.asyncio
    async def test_generate_job_with_no_request_leaves_payload_null(
        self, test_session: AsyncSession
    ) -> None:
        """generate_job(None) is still valid and stores no payload."""
        from app.services.implementations.job_service import JobService

        service = JobService(logger=MagicMock(), session=test_session)
        job_id = await service.generate_job()

        job = await service.get_job(job_id)
        assert job is not None
        assert job.input_payload is None

    @pytest.mark.asyncio
    async def test_cancel_pending_job(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """POST /jobs/{id}/cancel marks a pending job as cancelled."""
        from app.models.job import Job

        job = Job(progress=ProgressEnum.PENDING)
        test_session.add(job)
        await test_session.commit()

        response = await async_client.post(f"/jobs/{job.job_id}/cancel")

        assert response.status_code == 200
        body = response.json()
        assert body["progress"] == "Cancelled"
        await test_session.refresh(job)
        assert job.progress == ProgressEnum.CANCELLED
        assert job.finished_at is not None

    @pytest.mark.asyncio
    async def test_cancel_running_job_prevents_late_completion(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """A cancelled running job stays cancelled if worker completion arrives later."""
        from app.models.job import Job
        from app.services.implementations.job_service import JobService

        job = Job(progress=ProgressEnum.RUNNING)
        test_session.add(job)
        await test_session.commit()

        response = await async_client.post(f"/jobs/{job.job_id}/cancel")

        assert response.status_code == 200
        assert response.json()["progress"] == "Cancelled"

        service = JobService(logger=MagicMock(), session=test_session)
        await service.update_progress(job.job_id, ProgressEnum.COMPLETED)
        await test_session.refresh(job)
        assert job.progress == ProgressEnum.CANCELLED

    @pytest.mark.asyncio
    async def test_cancel_finished_job_is_safe_noop(
        self, async_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        """Cancelling completed/failed work returns the existing terminal state."""
        from app.models.job import Job

        job = Job(progress=ProgressEnum.COMPLETED)
        test_session.add(job)
        await test_session.commit()

        response = await async_client.post(f"/jobs/{job.job_id}/cancel")

        assert response.status_code == 200
        assert response.json()["progress"] == "Completed"
        await test_session.refresh(job)
        assert job.progress == ProgressEnum.COMPLETED

    @pytest.mark.asyncio
    async def test_cancel_job_not_found(self, async_client: AsyncClient) -> None:
        """POST /jobs/{id}/cancel returns 404 for an unknown job."""
        response = await async_client.post(f"/jobs/{uuid4()}/cancel")

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_enqueue_cancelled_job_does_not_run(
        self, test_session: AsyncSession
    ) -> None:
        """enqueue is only a doorbell: cancelled jobs stay cancelled."""
        from app.models.job import Job
        from app.services.implementations.job_service import JobService

        job = Job(progress=ProgressEnum.CANCELLED)
        test_session.add(job)
        await test_session.commit()

        service = JobService(logger=MagicMock(), session=test_session)
        await service.enqueue(job.job_id)

        await test_session.refresh(job)
        assert job.progress == ProgressEnum.CANCELLED


class TestSystemSettingsRoutes:
    """Test suite for system settings API routes."""

    @pytest.mark.asyncio
    async def test_get_system_settings(self, async_client: AsyncClient) -> None:
        """GET /system-settings returns the singleton row, never null."""
        response = await async_client.get("/system-settings/")
        assert response.status_code == 200

        body = response.json()
        assert body is not None
        assert body["system_settings_id"]
        assert body["boxes_per_car"] == 10  # model defaults
        assert body["delivery_types"] == ["Family", "School"]

    @pytest.mark.asyncio
    async def test_get_system_settings_without_a_row_is_a_server_error(
        self, test_session: AsyncSession
    ) -> None:
        """Built inline because async_client creates the row under test."""
        app = create_app()

        async def _session() -> AsyncGenerator[AsyncSession, None]:
            yield test_session

        app.dependency_overrides[get_session] = _session
        app.dependency_overrides[require_admin] = lambda: True

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test/api") as ac:
            response = await ac.get("/system-settings/")

        assert response.status_code == 500

    @pytest.mark.asyncio
    async def test_patch_system_settings(self, async_client: AsyncClient) -> None:
        """PATCH /system-settings creates or updates the singleton row."""
        response = await async_client.patch(
            "/system-settings/",
            json={
                "boxes_per_car": 12,
                "contact_phone": "+12125551234",
                "delivery_types": ["School", "Family", "Pantry"],
                "email_reminders": [
                    {"days_before": 1, "time": "09:00:00"},
                    {"days_before": 0, "time": "11:00:00"},
                ],
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["boxes_per_car"] == 12
        assert body["contact_phone"] == "tel:+1-212-555-1234"
        assert body["delivery_types"] == ["School", "Family", "Pantry"]
        assert body["email_reminders"] == [
            {"days_before": 1, "time": "09:00:00"},
            {"days_before": 0, "time": "11:00:00"},
        ]

    @pytest.mark.asyncio
    async def test_import_fields_default_to_the_builtin_columns(
        self, async_client: AsyncClient
    ) -> None:
        """A fresh row ships the columns the importer has always expected."""
        response = await async_client.get("/system-settings/")
        assert response.status_code == 200
        fields = response.json()["import_fields"]
        assert [f["key"] for f in fields] == [
            "contact_name",
            "guardian_name",
            "address",
            "delivery_group",
            "phone_primary",
            "phone_secondary",
            "num_children",
            "dietary_restrictions",
            "halal",
        ]
        assert all(f["builtin"] for f in fields)

    @pytest.mark.asyncio
    async def test_patch_import_fields_adds_a_custom_column(
        self, async_client: AsyncClient
    ) -> None:
        """An admin-defined column is stored alongside the built-ins."""
        current = (await async_client.get("/system-settings/")).json()["import_fields"]
        custom = {
            "key": "allergies",
            "label": "Allergies",
            "data_type": "Text",
            "required": False,
            "delivery_types": ["Family"],
            "builtin": False,
        }
        response = await async_client.patch(
            "/system-settings/", json={"import_fields": [*current, custom]}
        )
        assert response.status_code == 200, response.text
        stored = response.json()["import_fields"]
        assert stored[-1]["key"] == "allergies"
        assert stored[-1]["builtin"] is False
        assert stored[-1]["delivery_types"] == ["Family"]

    @pytest.mark.asyncio
    async def test_patch_import_fields_rejects_dropping_a_builtin(
        self, async_client: AsyncClient
    ) -> None:
        """Built-in columns back Location fields, so they cannot be removed."""
        current = (await async_client.get("/system-settings/")).json()["import_fields"]
        without_address = [f for f in current if f["key"] != "address"]
        response = await async_client.patch(
            "/system-settings/", json={"import_fields": without_address}
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_patch_import_fields_rejects_duplicate_keys(
        self, async_client: AsyncClient
    ) -> None:
        """Keys address a column, so two columns cannot share one."""
        current = (await async_client.get("/system-settings/")).json()["import_fields"]
        response = await async_client.patch(
            "/system-settings/", json={"import_fields": [*current, current[0]]}
        )
        assert response.status_code == 422
        # The message names the offender so the admin can find it.
        assert current[0]["key"] in str(response.json())

    @pytest.mark.asyncio
    async def test_locked_import_field_stays_required(
        self, async_client: AsyncClient
    ) -> None:
        """Address cannot be made optional: it is what gets geocoded."""
        current = (await async_client.get("/system-settings/")).json()["import_fields"]
        # Relax both: one is structurally required, the other is not.
        relaxed = [
            {**f, "required": False}
            if f["key"] in {"address", "dietary_restrictions"}
            else f
            for f in current
        ]
        response = await async_client.patch(
            "/system-settings/", json={"import_fields": relaxed}
        )
        assert response.status_code == 200, response.text
        stored = {f["key"]: f for f in response.json()["import_fields"]}
        assert stored["address"]["required"] is True
        # A column with no structural role honours the admin's choice.
        assert stored["dietary_restrictions"]["required"] is False

    @pytest.mark.asyncio
    async def test_patch_support_phone_is_normalised(
        self, async_client: AsyncClient
    ) -> None:
        """support_phone is stored RFC 3966, like every other number."""
        response = await async_client.patch(
            "/system-settings/", json={"support_phone": "519-576-3443"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["support_phone"] == "tel:+1-519-576-3443"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key", ["boxes_per_car", "children_per_box", "dropoff_minutes"]
    )
    async def test_clearing_a_numeric_setting_is_reported_against_its_field(
        self, async_client: AsyncClient, key: str
    ) -> None:
        """null is a field error, not the table model's raw ValidationError."""
        response = await async_client.patch("/system-settings/", json={key: None})
        assert response.status_code == 422, response.text
        [error] = response.json()["detail"]
        assert error["loc"] == ["body", key]
        assert "This field is required" in error["msg"]

    @pytest.mark.asyncio
    async def test_unroutable_warehouse_is_reported_against_its_field(
        self, client_with_overrides: Any
    ) -> None:
        """A failed geocode names warehouse_location, so the form can mark it."""
        service = SystemSettingsService(
            logging.getLogger(__name__),
            FakeGoogleMapsClient(),  # type: ignore[arg-type]
        )
        client = await client_with_overrides(
            {get_system_settings_service: lambda: service}
        )
        response = await client.patch(
            "/system-settings/", json={"warehouse_location": "Invalid Street"}
        )
        assert response.status_code == 422, response.text
        [error] = response.json()["detail"]
        assert error["loc"] == ["body", "warehouse_location"]
        assert "Geocoding failed" in error["msg"]

    @pytest.mark.asyncio
    async def test_patch_system_settings_rejects_empty_delivery_types(
        self, async_client: AsyncClient
    ) -> None:
        """PATCH /system-settings rejects unusable delivery type lists."""
        response = await async_client.patch(
            "/system-settings/", json={"delivery_types": ["School", ""]}
        )
        assert response.status_code == 422

    async def _create_location(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        location_group_id: str,
        *,
        delivery_type: str,
        name: str,
        phone_primary: str,
    ) -> str:
        """Create a location and return its id (helper for guard/rename tests)."""
        response = await async_client.post(
            "/locations/",
            json={
                **sample_location_data,
                "location_group_id": location_group_id,
                "name": name,
                "contact_name": name,
                "phone_primary": phone_primary,
                "delivery_type": delivery_type,
            },
        )
        assert response.status_code == 201, response.text
        return str(response.json()["location_id"])

    async def _take_off_roster(
        self, test_session: AsyncSession, location_id: str
    ) -> None:
        """Retire a location -> Inactive.

        Writes the flag directly, the way the roster import does: locations
        have no update endpoint, because a household is created and replaced
        rather than edited in place.
        """
        location = await test_session.get(Location, UUID(location_id))
        assert location is not None
        location.in_roster = False
        await test_session.commit()

    @pytest.mark.asyncio
    async def test_patch_blocks_removing_delivery_type_in_active_use(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Removing a delivery type an on-roster location uses is blocked (409)."""
        await self._create_location(
            async_client,
            sample_location_data,
            str(test_location_group.location_group_id),
            delivery_type="School",
            name="Central Elementary",
            phone_primary="tel:+1-519-576-1101",
        )

        response = await async_client.patch(
            "/system-settings/", json={"delivery_types": ["Family"]}
        )

        assert response.status_code == 409
        assert "School" in response.json()["detail"]

        # The removal must not have persisted: the stored list still carries it.
        settings = await async_client.get("/system-settings/")
        assert "School" in settings.json()["delivery_types"]

    @pytest.mark.asyncio
    async def test_patch_allows_removing_unused_delivery_type(
        self, async_client: AsyncClient
    ) -> None:
        """A delivery type no location uses can be removed freely."""
        await async_client.patch(
            "/system-settings/",
            json={"delivery_types": ["School", "Family", "Pantry"]},
        )

        response = await async_client.patch(
            "/system-settings/", json={"delivery_types": ["School", "Family"]}
        )

        assert response.status_code == 200
        assert response.json()["delivery_types"] == ["School", "Family"]

    @pytest.mark.asyncio
    async def test_patch_allows_removing_type_used_only_by_inactive_location(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Off-roster (Inactive) locations don't block removing their type."""
        await async_client.patch(
            "/system-settings/",
            json={"delivery_types": ["School", "Family", "Pantry"]},
        )
        location_id = await self._create_location(
            async_client,
            sample_location_data,
            str(test_location_group.location_group_id),
            delivery_type="Pantry",
            name="Old Pantry",
            phone_primary="tel:+1-519-576-1104",
        )
        await self._take_off_roster(test_session, location_id)

        response = await async_client.patch(
            "/system-settings/", json={"delivery_types": ["School", "Family"]}
        )

        assert response.status_code == 200
        assert response.json()["delivery_types"] == ["School", "Family"]

    @pytest.mark.asyncio
    async def test_rename_delivery_type_cascades_to_locations(
        self,
        async_client: AsyncClient,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Renaming a type updates the settings list and every location using it."""
        location_id = await self._create_location(
            async_client,
            sample_location_data,
            str(test_location_group.location_group_id),
            delivery_type="School",
            name="Central Elementary",
            phone_primary="tel:+1-519-576-1101",
        )

        response = await async_client.post(
            "/system-settings/delivery-types/rename",
            json={"old_name": "School", "new_name": "Elementary"},
        )

        assert response.status_code == 200, response.text
        delivery_types = response.json()["delivery_types"]
        assert "Elementary" in delivery_types
        assert "School" not in delivery_types

        # The location now carries the new name and filters under it.
        location = await async_client.get(f"/locations/{location_id}")
        assert location.json()["delivery_type"] == "Elementary"
        filtered = await async_client.get(
            "/locations/", params={"delivery_type": "Elementary"}
        )
        ids = {loc["location_id"] for loc in filtered.json()["items"]}
        assert location_id in ids

    @pytest.mark.asyncio
    async def test_rename_delivery_type_cascades_to_inactive_locations(
        self,
        async_client: AsyncClient,
        test_session: AsyncSession,
        sample_location_data: dict[str, Any],
        test_location_group: Any,
    ) -> None:
        """Rename preserves identity, so it follows Inactive locations too."""
        await async_client.patch(
            "/system-settings/",
            json={"delivery_types": ["School", "Family", "Pantry"]},
        )
        location_id = await self._create_location(
            async_client,
            sample_location_data,
            str(test_location_group.location_group_id),
            delivery_type="Pantry",
            name="Old Pantry",
            phone_primary="tel:+1-519-576-1104",
        )
        await self._take_off_roster(test_session, location_id)

        response = await async_client.post(
            "/system-settings/delivery-types/rename",
            json={"old_name": "Pantry", "new_name": "Food Bank"},
        )

        assert response.status_code == 200, response.text
        location = await async_client.get(f"/locations/{location_id}")
        assert location.json()["delivery_type"] == "Food Bank"

    @pytest.mark.asyncio
    async def test_rename_delivery_type_rejects_unknown_source(
        self, async_client: AsyncClient
    ) -> None:
        """Renaming a type that isn't configured fails fast (422)."""
        response = await async_client.post(
            "/system-settings/delivery-types/rename",
            json={"old_name": "Nonexistent", "new_name": "Whatever"},
        )
        assert response.status_code == 422
        assert "Nonexistent" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_rename_delivery_type_rejects_existing_target(
        self, async_client: AsyncClient
    ) -> None:
        """Renaming onto an existing type would merge two types, so it's blocked."""
        response = await async_client.post(
            "/system-settings/delivery-types/rename",
            json={"old_name": "School", "new_name": "Family"},
        )
        assert response.status_code == 422
        assert "already exists" in response.json()["detail"]


class _FakeUploadResult:
    def __init__(self, url: str, filename: str) -> None:
        self.url = url
        self.filename = filename


class _FakeGCP:
    """Stand-in for GCPStorageClient. Constructed with no args so it can be
    passed directly as a dependency override (FastAPI inspects __init__ params);
    set upload_error / delete_error on the instance to simulate failures.
    """

    upload_error: Exception | None = None
    delete_error: Exception | None = None

    def upload_file(self, _contents: bytes, filename: str, _content_type: str) -> Any:
        if self.upload_error:
            raise self.upload_error
        return _FakeUploadResult(url=f"https://gcs.test/{filename}", filename=filename)

    def delete_file(self, _filename: str) -> None:
        if self.delete_error:
            raise self.delete_error


class TestUploadRoutes:
    """Test suite for upload API routes (GCP client stubbed)."""

    @pytest.mark.asyncio
    async def test_upload_image_success(self, client_with_overrides: Any) -> None:
        """POST /upload returns the stored file's url + filename."""
        from app.dependencies.services import get_gcp_storage_client

        client = await client_with_overrides({get_gcp_storage_client: _FakeGCP})
        response = await client.post(
            "/upload/", files={"file": ("pic.png", b"data", "image/png")}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["filename"] == "pic.png"
        assert body["url"].endswith("pic.png")

    @pytest.mark.asyncio
    async def test_upload_rejects_bad_content_type(
        self, client_with_overrides: Any
    ) -> None:
        """POST /upload rejects unsupported content types with 400."""
        from app.dependencies.services import get_gcp_storage_client

        client = await client_with_overrides({get_gcp_storage_client: _FakeGCP})
        response = await client.post(
            "/upload/", files={"file": ("notes.txt", b"data", "text/plain")}
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_upload_rejects_oversize(self, client_with_overrides: Any) -> None:
        """POST /upload rejects files over the size limit with 400."""
        from app.dependencies.services import get_gcp_storage_client

        client = await client_with_overrides({get_gcp_storage_client: _FakeGCP})
        big = b"x" * (5 * 1024 * 1024 + 1)
        response = await client.post(
            "/upload/", files={"file": ("big.png", big, "image/png")}
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_upload_permission_denied_maps_to_403(
        self, client_with_overrides: Any
    ) -> None:
        """A GCS permission error maps to 403."""
        from app.dependencies.services import get_gcp_storage_client
        from app.utilities.gcp_client import GCSStorageError

        fake = _FakeGCP()
        fake.upload_error = GCSStorageError("upload failed: permission denied")
        client = await client_with_overrides({get_gcp_storage_client: lambda: fake})
        response = await client.post(
            "/upload/", files={"file": ("pic.png", b"data", "image/png")}
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_upload_storage_error_maps_to_503(
        self, client_with_overrides: Any
    ) -> None:
        """A generic GCS error maps to 503."""
        from app.dependencies.services import get_gcp_storage_client
        from app.utilities.gcp_client import GCSStorageError

        fake = _FakeGCP()
        fake.upload_error = GCSStorageError("bucket unavailable")
        client = await client_with_overrides({get_gcp_storage_client: lambda: fake})
        response = await client.post(
            "/upload/", files={"file": ("pic.png", b"data", "image/png")}
        )
        assert response.status_code == 503

    @pytest.mark.asyncio
    async def test_delete_image_success(self, client_with_overrides: Any) -> None:
        """DELETE /upload/{filename} succeeds."""
        from app.dependencies.services import get_gcp_storage_client

        client = await client_with_overrides({get_gcp_storage_client: _FakeGCP})
        response = await client.delete("/upload/pic.png")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_delete_image_not_found(self, client_with_overrides: Any) -> None:
        """DELETE /upload/{filename} returns 404 when the file is missing."""
        from app.dependencies.services import get_gcp_storage_client

        fake = _FakeGCP()
        fake.delete_error = FileNotFoundError("missing")
        client = await client_with_overrides({get_gcp_storage_client: lambda: fake})
        response = await client.delete("/upload/missing.png")
        assert response.status_code == 404


class TestDriverHistoryRoutes:
    """Test suite for the driver-history sub-router."""

    @staticmethod
    def _base(test_driver: Any) -> str:
        return f"/drivers/{test_driver.driver_id}/history"

    @pytest.mark.asyncio
    async def test_get_summary(
        self, async_client: AsyncClient, test_driver: Any
    ) -> None:
        """GET /summary returns lifetime + current-year km for the driver."""
        response = await async_client.get(f"{self._base(test_driver)}/summary")
        assert response.status_code == 200
        body = response.json()
        assert "lifetime_km" in body
        assert "current_year_km" in body
        assert "last_year_km" in body

    @pytest.mark.asyncio
    async def test_get_summary_driver_not_found(
        self, async_client: AsyncClient
    ) -> None:
        """GET /summary returns 404 for an unknown driver (rather than a
        zero-filled summary)."""
        response = await async_client.get(f"/drivers/{uuid4()}/history/summary")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_list_driver_history_empty(
        self, async_client: AsyncClient, test_driver: Any
    ) -> None:
        """GET / is a 404 for a driver with no frozen routes.

        Populated listings are covered in test_mileage_derived.py, which can
        freeze routes directly — km is derived, so there is no API that
        creates it.
        """
        response = await async_client.get(f"{self._base(test_driver)}/")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_list_driver_history_month_without_year(
        self, async_client: AsyncClient, test_driver: Any
    ) -> None:
        """GET /?month=... without a year is a 400."""
        response = await async_client.get(f"{self._base(test_driver)}/?month=1")
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_export_driver_history_empty(self, async_client: AsyncClient) -> None:
        """GET /drivers/all/history/{year}/export is a 404 when no driver has
        km in that year or the one before.

        The populated CSV path needs frozen routes to derive km from, so it
        lives in test_mileage_derived.py.
        """
        response = await async_client.get("/drivers/all/history/2025/export")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_mark_read_and_is_read_status(
        self,
        authed_async_client: AsyncClient,
        test_admin_user: Any,
        sample_announcement_data: dict[str, Any],
    ) -> None:
        """Test POST /announcements/mark-read and is_read on GET /announcements/."""
        user_id = str(test_admin_user.user_id)

        # Create an announcement
        create_resp = await authed_async_client.post(
            "/announcements/", json=sample_announcement_data
        )
        assert create_resp.status_code == 201

        # GET — is_read should be False (never marked read)
        resp = await authed_async_client.get("/announcements/")
        assert resp.status_code == 200
        assert resp.json()[0]["is_read"] is False

        # Mark as read (user derived from auth token)
        mark_resp = await authed_async_client.post("/announcements/mark-read")
        assert mark_resp.status_code == 200
        assert mark_resp.json()["user_id"] == user_id
        assert "last_read_at" in mark_resp.json()
        first_last_read_at = mark_resp.json()["last_read_at"]

        mark_again = await authed_async_client.post("/announcements/mark-read")
        assert mark_again.status_code == 200
        assert mark_again.json()["user_id"] == user_id
        assert mark_again.json()["last_read_at"] >= first_last_read_at

        # GET — is_read should be True now
        resp = await authed_async_client.get("/announcements/")
        assert resp.status_code == 200
        assert resp.json()[0]["is_read"] is True
