import { useSearchParams } from 'react-router-dom';

/** Search param naming the address whose side panel is open. */
const ADDRESS_PANEL_PARAM = 'location';

/** Link that opens an address's panel: on its route's page when it has one,
 * otherwise on the Addresses tab. */
export function addressPanelHref(
  locationId: string,
  routeId?: string | null
): string {
  const params = new URLSearchParams({ [ADDRESS_PANEL_PARAM]: locationId });
  if (routeId) return `/admin/routes/${routeId}?${params}`;
  params.set('tab', 'addresses');
  return `/admin/routes?${params}`;
}

/**
 * The open address panel lives in the URL so other pages (the notes feed's
 * "View address") can link straight to it. Replaced rather than pushed, like
 * the Routes tab param, so Back leaves the page instead of reopening panels.
 */
export function useAddressPanelParam() {
  const [searchParams, setSearchParams] = useSearchParams();
  const locationId = searchParams.get(ADDRESS_PANEL_PARAM);

  const setLocationId = (id: string | null) => {
    const next = new URLSearchParams(searchParams);
    if (id) next.set(ADDRESS_PANEL_PARAM, id);
    else next.delete(ADDRESS_PANEL_PARAM);
    setSearchParams(next, { replace: true });
  };

  return {
    locationId,
    openAddress: (id: string) => setLocationId(id),
    closeAddress: () => setLocationId(null),
  };
}
