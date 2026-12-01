import { useMemo } from 'react';

import type {
  LocationRead,
  LocationStatusEnum,
} from '@/api/generated/types.gen';
import type { Column } from '@/common/components';
import {
  Button,
  DataTable,
  FilterChip,
  FilterChipGroup,
  HighlightText,
  Modal,
  ModalContent,
  ModalDescription,
  ModalFooter,
  ModalHeader,
  ModalTitle,
  Pagination,
  TableToolbar,
} from '@/common/components';
import { formatPhone, formatShortDate, orDash } from '@/common/utils';

import type { AddressesTabState } from '../hooks';
import { useAddressPanelParam } from '../hooks';
import { AddressActionsCell } from './AddressActionsCell';
import { AddressPanel } from './AddressPanel';
import { EmptyState } from './EmptyState';
import { RowActionCell } from './RowActionCell';
import { StatusHeader } from './StatusHeader';

const STATUSES: LocationStatusEnum[] = ['Active', 'Unscheduled', 'Inactive'];

// No sortValue: sorting is server-side (useAddressesTabState).
const COLUMNS: Column<LocationRead>[] = [
  {
    key: 'contact_name',
    header: 'Contact Name',
    render: (row) => row.contact_name,
  },
  { key: 'address', header: 'Address', render: (row) => row.address },
  {
    key: 'phone_primary',
    header: 'Phone number',
    render: (row) =>
      orDash(row.phone_primary && formatPhone(row.phone_primary)),
  },
  {
    key: 'assigned_route',
    header: 'Assigned Route',
    render: (row) => orDash(row.assigned_route),
  },
  {
    key: 'delivery_group',
    header: 'Delivery Group',
    render: (row) => row.location_group_name,
  },
  {
    key: 'last_delivery',
    header: 'Last Delivery',
    sortable: true,
    // Never-delivered rows sort to the end; the server handles that.
    render: (row) =>
      orDash(row.last_delivery_date && formatShortDate(row.last_delivery_date)),
  },
  {
    key: 'total_deliveries',
    header: 'Deliveries',
    render: (row) => row.total_deliveries,
  },
  {
    key: 'num_children',
    header: '# of Children',
    render: (row) => row.num_children,
  },
  {
    key: 'dietary_restrictions',
    header: 'Food restrictions',
    render: (row) => orDash(row.dietary_restrictions),
  },
  { key: 'halal', header: 'Halal', render: (row) => (row.halal ? 'Y' : 'N') },
  {
    key: 'latest_note',
    header: 'Notes',
    render: (row) => orDash(row.latest_note),
  },
  {
    key: 'status',
    sortable: true,
    header: (
      <StatusHeader>
        <p>
          <span className="font-semibold">Active:</span> Scheduled on an
          upcoming route
        </p>
        <p>
          <span className="font-semibold">Unscheduled:</span> On the roster but
          not on an upcoming route
        </p>
        <p>
          <span className="font-semibold">Inactive:</span> Not on the current
          roster
        </p>
      </StatusHeader>
    ),
    render: (row) => row.status,
  },
];

// Every text column the server's `search` matches gets the highlight, so a hit
// is visible wherever it landed rather than only in the address.
const HIGHLIGHTED: Record<
  string,
  (row: LocationRead) => string | null | undefined
> = {
  contact_name: (row) => row.contact_name,
  address: (row) => row.address,
  delivery_group: (row) => row.location_group_name,
  dietary_restrictions: (row) => row.dietary_restrictions,
};

type RouteAddressesTabProps = AddressesTabState;

export function RouteAddressesTab({
  rows,
  sort,
  toggleSort,
  page,
  setPage,
  totalPages,
  deliveryTypes,
  search,
  searchTerm,
  filterOpen,
  setFilterOpen,
  draftFilters,
  hasActiveFilters,
  openFilters,
  toggleDraft,
  draftHasSelections,
  clearDraft,
  handleApply,
}: RouteAddressesTabProps) {
  const { locationId, openAddress, closeAddress } = useAddressPanelParam();
  const columns = useMemo<Column<LocationRead>[]>(
    () =>
      COLUMNS.map((col) => {
        const text = HIGHLIGHTED[col.key];
        if (text) {
          return {
            ...col,
            render: (row: LocationRead) => (
              <HighlightText text={orDash(text(row))} query={searchTerm} />
            ),
          };
        }
        if (col.key === 'status') {
          // The kebab shares the Status cell (last column) so it doesn't
          // compete for table width — same treatment as Groups and Routes.
          return {
            ...col,
            render: (row: LocationRead) => (
              <div className="flex items-center justify-between gap-10">
                <span>{row.status}</span>
                <RowActionCell>
                  <AddressActionsCell row={row} />
                </RowActionCell>
              </div>
            ),
          };
        }
        return col;
      }),
    [searchTerm]
  );

  return (
    <>
      <TableToolbar
        search={search}
        showFilter
        onFilterClick={openFilters}
        hasActiveFilters={hasActiveFilters}
      />

      <DataTable
        columns={columns}
        rows={rows}
        getRowKey={(r) => r.location_id}
        sort={sort}
        onSortChange={toggleSort}
        onRowClick={(r) => openAddress(r.location_id)}
        getRowClassName={(r) =>
          r.location_id === locationId ? 'bg-blue-50' : undefined
        }
        emptyState={
          <EmptyState
            title="No addresses yet"
            description="Try adjusting or clearing your filters"
            image="boy-edge-case-with-questions"
          />
        }
      />

      <Pagination page={page} totalPages={totalPages} onPageChange={setPage} />

      <Modal open={filterOpen} onOpenChange={setFilterOpen}>
        <ModalContent>
          <ModalHeader>
            <ModalTitle variant="form">Filters</ModalTitle>
            <ModalDescription>Addresses</ModalDescription>
          </ModalHeader>

          <div className="flex flex-col gap-4">
            <FilterChipGroup label="Status">
              {STATUSES.map((status) => (
                <FilterChip
                  key={status}
                  selected={draftFilters.statuses.has(status)}
                  onClick={() => toggleDraft('statuses', status)}
                >
                  {status}
                </FilterChip>
              ))}
            </FilterChipGroup>

            <FilterChipGroup label="Delivery Type">
              {deliveryTypes.map((type) => (
                <FilterChip
                  key={type}
                  selected={draftFilters.deliveryTypes.has(type)}
                  onClick={() => toggleDraft('deliveryTypes', type)}
                >
                  {type}
                </FilterChip>
              ))}
            </FilterChipGroup>
          </div>

          <ModalFooter className="mt-4">
            {/* Clear All only empties the dialog's chips; Apply persists them,
                which is also how an applied filter gets cleared. */}
            <Button
              variant="secondary"
              disabled={!draftHasSelections}
              className="disabled:pointer-events-auto disabled:cursor-not-allowed"
              onClick={clearDraft}
            >
              Clear all
            </Button>
            <Button variant="primary" onClick={handleApply}>
              Apply
            </Button>
          </ModalFooter>
        </ModalContent>
      </Modal>

      {locationId && (
        <AddressPanel
          key={locationId}
          locationId={locationId}
          onClose={closeAddress}
        />
      )}
    </>
  );
}
