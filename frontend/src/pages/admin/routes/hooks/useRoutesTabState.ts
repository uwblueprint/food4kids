import { useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';

import type {
  DriverAssignmentStatusEnum,
  RouteStatusEnum,
  RouteWithDateRead,
} from '@/api/generated/types.gen';
import { useRoutes } from '@/api/routes';
import type {
  UsePaginationReturn,
  UseSearchReturn,
  UseTableSortReturn,
} from '@/common/hooks';
import {
  clampPage,
  TABLE_PAGE_SIZE,
  useDebouncedValue,
  usePagination,
  useSearch,
  useTableSort,
} from '@/common/hooks';
import { toNaiveDateString } from '@/common/utils';

import type { UseRouteFiltersReturn } from './useRouteFilters';
import { routeFiltersToQuery, useRouteFilters } from './useRouteFilters';

const SORT_KEYS = {
  group_name: 'group_name',
  drive_date: 'drive_date',
  delivery_type: 'delivery_type',
  status: 'status',
} as const;

export interface RoutesTabState
  extends UseRouteFiltersReturn, UsePaginationReturn, UseTableSortReturn {
  rows: RouteWithDateRead[];
  totalPages: number;
  search: UseSearchReturn;
  /** Debounced search term the rows were filtered by, for highlighting. */
  searchTerm: string;
  /** Upcoming routes with no driver, across the filters but not the search. */
  unassignedCount: number;
  bannerDismissed: boolean;
  dismissBanner: () => void;
}

/** Query params a link can use to open the Routes tab pre-filtered. */
export const ROUTE_FILTER_PARAMS = {
  driverStatus: 'driver_status',
  routeStatus: 'route_status',
} as const;

const DRIVER_STATUSES: readonly DriverAssignmentStatusEnum[] = [
  'Assigned',
  'Unassigned',
];
const ROUTE_STATUSES: readonly RouteStatusEnum[] = ['Upcoming', 'Completed'];

function readParam<T extends string>(
  params: URLSearchParams,
  key: string,
  allowed: readonly T[]
): Set<T> {
  return new Set(
    params.getAll(key).filter((v): v is T => allowed.includes(v as T))
  );
}

export function useRoutesTabState(): RoutesTabState {
  const search = useSearch();
  const [searchParams, setSearchParams] = useSearchParams();
  // Deep-link filters (e.g. the homepage Unassigned card's "View all") seed
  // the applied filters once. The params are then dropped from the URL so a
  // refresh after the reader clears them doesn't bring them back.
  const [initialFilters] = useState(() => ({
    driverStatuses: readParam(
      searchParams,
      ROUTE_FILTER_PARAMS.driverStatus,
      DRIVER_STATUSES
    ),
    routeStatuses: readParam(
      searchParams,
      ROUTE_FILTER_PARAMS.routeStatus,
      ROUTE_STATUSES
    ),
  }));
  const filters = useRouteFilters(initialFilters);
  useEffect(() => {
    const keys = Object.values(ROUTE_FILTER_PARAMS);
    if (!keys.some((k) => searchParams.has(k))) return;
    const next = new URLSearchParams(searchParams);
    keys.forEach((k) => next.delete(k));
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams]);
  const [bannerDismissed, setBannerDismissed] = useState(false);

  // Debounced so the server query fires once typing pauses. Filters by driver
  // name, route name, or group name (GET /routes?search); the chips narrow
  // server-side too.
  const searchTerm = useDebouncedValue(search.value).trim();

  // Server-side so the sort spans all pages.
  const { sort, toggleSort } = useTableSort();
  const sortKey = SORT_KEYS[sort?.key as keyof typeof SORT_KEYS];

  const filterQuery = routeFiltersToQuery(filters.appliedFilters);
  const query = {
    search: searchTerm || undefined,
    ...filterQuery,
    ...(sortKey && { sort_by: sortKey, order: sort?.dir }),
  };
  const { page: requestedPage, setPage } = usePagination(JSON.stringify(query));
  const { data } = useRoutes({
    ...query,
    page: requestedPage,
    page_size: TABLE_PAGE_SIZE,
  });
  const rows = useMemo(() => data?.items ?? [], [data]);
  const totalPages = data?.total_pages ?? 0;

  // Counted server-side rather than from `rows`: the banner is about the whole
  // filtered result set and `rows` is one page of it. page_size 1 because only
  // the total is wanted — the item itself is thrown away. Both the
  // driver-assignment chip and the search box are deliberately dropped: the
  // banner answers "how many routes still need a driver", and a search that
  // matches a driver's name can never match an unassigned route, so carrying
  // it through would zero the banner out for reasons unrelated to the answer.
  // Past routes are left out, matching the homepage's Unassigned card.
  const { data: unassigned } = useRoutes({
    ...filterQuery,
    driver_assignment_status: ['Unassigned'],
    start_date: toNaiveDateString(new Date()),
    page_size: 1,
  });

  return {
    ...filters,
    rows,
    sort,
    toggleSort,
    page: clampPage(requestedPage, totalPages, setPage),
    setPage,
    totalPages,
    search,
    searchTerm,
    unassignedCount: unassigned?.total ?? 0,
    bannerDismissed,
    dismissBanner: () => setBannerDismissed(true),
  };
}
