import type { ReactNode } from 'react';

import type { RouteGroupRead } from '@/api/generated/types.gen';
import { useRoutes } from '@/api/routes';
import { formatDateTimeAt, orDash, parseDateOnly } from '@/common/utils';

import { PanelRouteList } from './PanelRouteList';
import { SidePanel } from './SidePanel';

/** "Tuesday, Oct 14" */
const formatHeaderDate = (isoDate: string): string =>
  parseDateOnly(isoDate).toLocaleDateString('en-US', {
    weekday: 'long',
    month: 'short',
    day: 'numeric',
  });

function Stat({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1">
      <dt className="text-p1 text-grey-500 font-bold">{label}</dt>
      <dd className="text-m-p1 text-grey-500">{children}</dd>
    </div>
  );
}

interface RouteGroupPanelProps {
  group: RouteGroupRead;
  onClose: () => void;
}

export function RouteGroupPanel({ group, onClose }: RouteGroupPanelProps) {
  const { data, isLoading } = useRoutes({
    route_group_id: group.route_group_id,
    page_size: 200,
  });

  return (
    <SidePanel
      title={group.name}
      subtitle={
        <p className="text-p1 text-grey-400 mt-1">
          {formatHeaderDate(group.drive_date)}
        </p>
      }
      closeLabel="Close route group panel"
      onClose={onClose}
    >
      <section className="rounded-2xl bg-white p-5">
        <h3 className="text-h2 text-grey-500 mb-4 font-bold">Group Overview</h3>
        <dl className="grid grid-cols-3 gap-x-4 gap-y-4">
          <Stat label="Delivery Type">{orDash(group.delivery_type)}</Stat>
          <Stat label="Routes">{orDash(group.num_routes)}</Stat>
          <Stat label="Locations">{orDash(group.num_locations)}</Stat>
          <Stat label="Boxes">{orDash(group.num_boxes)}</Stat>
          <Stat label="Drivers">{orDash(group.num_drivers_assigned)}</Stat>
          <Stat label="Status">{group.status}</Stat>
        </dl>
      </section>

      <section className="rounded-2xl bg-white p-5">
        <h3 className="text-h2 text-grey-500 mb-3 font-bold">
          Routes in this Group
        </h3>
        <PanelRouteList
          routes={data?.items ?? []}
          isLoading={isLoading}
          emptyText="No routes generated yet"
        />
      </section>

      {group.created_at && (
        <p className="text-p1 text-grey-400 text-center">
          Group created on {formatDateTimeAt(group.created_at)}
        </p>
      )}
    </SidePanel>
  );
}
