import { Link } from 'react-router-dom';

import { useDrivers } from '@/api/drivers';
import type { RouteWithDateRead } from '@/api/generated/types.gen';
import { useUpdateRoute } from '@/api/routes';
import ExternalLinkIcon from '@/assets/icons/external-link.svg?react';
import {
  Dropdown,
  DropdownContent,
  DropdownItem,
  DropdownTrigger,
  DropdownValue,
} from '@/common/components';

import { DEFAULT_START_TIME } from './ReassignDriverModal';

/** Route number badges cycle through the brand palette, per the design. */
const BADGE_COLORS = [
  'bg-brand-light-blue',
  'bg-brand-orange',
  'bg-brand-pink',
  'bg-brand-green',
] as const;

// Radix Select reserves '' for "no value", so unassigned needs its own value.
const UNASSIGNED = 'unassigned';

const NO_DRIVER = 'No Driver Assigned';

const DRIVER_COLUMN = 'w-40 shrink-0';

/**
 * Assigns a driver straight from the panel. The API rejects an assigned route
 * with no start time, so a route that has none gets the same default the
 * assign dialog offers.
 */
function RouteDriverSelect({ route }: { route: RouteWithDateRead }) {
  const { data: drivers = [] } = useDrivers();
  const { mutate: updateRoute, isPending, isError } = useUpdateRoute();

  // The current driver may fall outside the fetched list (e.g. inactive), and
  // Radix renders a blank trigger for a value with no matching item.
  const currentMissing =
    route.driver_id && !drivers.some((d) => d.driver_id === route.driver_id);

  const handleChange = (value: string) => {
    const driverId = value === UNASSIGNED ? null : value;
    if (driverId === (route.driver_id ?? null)) return;
    updateRoute({
      path: { route_id: route.route_id },
      body: driverId
        ? {
            driver_id: driverId,
            start_time: route.start_time ?? `${DEFAULT_START_TIME}:00`,
          }
        : { driver_id: null },
    });
  };

  return (
    <div className="flex flex-col items-end gap-1">
      <Dropdown
        value={route.driver_id ?? UNASSIGNED}
        onValueChange={handleChange}
        disabled={isPending}
      >
        <DropdownTrigger
          aria-label={`Driver for ${route.name}`}
          className={`text-p3 py-1.5 [&>span]:truncate ${DRIVER_COLUMN}`}
        >
          <DropdownValue />
        </DropdownTrigger>
        {/* Wider than the narrow trigger so names don't wrap; end-aligned so
            it grows leftward instead of past the screen edge. */}
        <DropdownContent
          align="end"
          className="w-auto min-w-[var(--radix-select-trigger-width)] whitespace-nowrap"
        >
          <DropdownItem value={UNASSIGNED}>{NO_DRIVER}</DropdownItem>
          {currentMissing && route.driver_id && (
            <DropdownItem value={route.driver_id}>
              {route.driver_name}
            </DropdownItem>
          )}
          {drivers.map((driver) => (
            <DropdownItem key={driver.driver_id} value={driver.driver_id}>
              {driver.first_name} {driver.last_name}
            </DropdownItem>
          ))}
        </DropdownContent>
      </Dropdown>
      {isError && (
        <span className="text-p3 text-red">Couldn&apos;t update driver</span>
      )}
    </div>
  );
}

interface PanelRouteListProps {
  routes: RouteWithDateRead[];
  isLoading: boolean;
  emptyText: string;
  /** Off for routes already driven: their driver is history, not a choice. */
  editableDriver?: boolean;
}

/** Numbered route rows for a side panel: name (opens in a new tab), stop and
 * box counts, and the driver. */
export function PanelRouteList({
  routes,
  isLoading,
  emptyText,
  editableDriver = true,
}: PanelRouteListProps) {
  return (
    <>
      <div className="text-grey-400 flex justify-between pb-2 text-[13px]">
        <span>Route Name</span>
        <span className={DRIVER_COLUMN}>Driver Name</span>
      </div>
      {isLoading ? null : routes.length ? (
        <ul className="divide-grey-200 flex flex-col divide-y">
          {routes.map((route, index) => (
            <li
              key={route.route_id}
              className="flex items-center justify-between gap-3 py-3"
            >
              <div className="flex min-w-0 items-center gap-3">
                <span
                  className={`flex size-6 shrink-0 items-center justify-center rounded-full text-xs font-bold text-white ${BADGE_COLORS[index % BADGE_COLORS.length]}`}
                >
                  {index + 1}
                </span>
                <div className="min-w-0">
                  <Link
                    to={`/admin/routes/${route.route_id}`}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-p1 flex items-center gap-1 font-semibold text-blue-300 hover:underline"
                  >
                    <span className="truncate">{route.name}</span>
                    <ExternalLinkIcon className="size-3.5 shrink-0" />
                  </Link>
                  <p className="text-p3 text-grey-400 whitespace-nowrap">
                    {route.num_stops} {route.num_stops === 1 ? 'Stop' : 'Stops'}{' '}
                    · {route.box_total}{' '}
                    {route.box_total === 1 ? 'Box' : 'Boxes'}
                  </p>
                </div>
              </div>
              {editableDriver ? (
                <RouteDriverSelect route={route} />
              ) : (
                <span
                  className={`text-p3 text-grey-500 truncate ${DRIVER_COLUMN}`}
                >
                  {route.driver_name ?? NO_DRIVER}
                </span>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-p3 text-grey-400 py-3 text-center">{emptyText}</p>
      )}
    </>
  );
}
