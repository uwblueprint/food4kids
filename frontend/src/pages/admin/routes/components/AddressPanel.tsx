import type { ReactNode } from 'react';

import { useAddress } from '@/api/addresses';
import type { LocationStatusEnum, NoteRead } from '@/api/generated/types.gen';
import { useNotes } from '@/api/notes';
import { useRoutes } from '@/api/routes';
import deliveriesThisYearImg from '@/assets/illustrations/deliveries-this-year.png';
import lifetimeDeliveriesImg from '@/assets/illustrations/lifetime-deliveries.png';
import { Spinner } from '@/common/components';
import { formatDateTimeAt, formatPhone, orDash } from '@/common/utils';
import { cn } from '@/lib/utils';

import { PanelRouteList } from './PanelRouteList';
import { SidePanel } from './SidePanel';

const STATUS_COLORS: Record<LocationStatusEnum, string> = {
  Active: 'bg-brand-green',
  Unscheduled: 'bg-brand-orange',
  Inactive: 'bg-grey-400',
};

function SummaryCard({
  value,
  label,
  image,
}: {
  value: number;
  label: string;
  image: string;
}) {
  return (
    <div
      // The PNGs carry a 24px margin around 464×256 of artwork; oversizing
      // the background crops it so the art fills the card edge to edge.
      className="flex aspect-[29/16] flex-1 flex-col justify-start overflow-hidden rounded-xl bg-[length:110.35%_118.75%] bg-center p-3 text-white"
      style={{ backgroundImage: `url(${image})` }}
    >
      <p className="text-h3 font-nunito font-bold">{value}</p>
      <p className="text-[10px] leading-tight font-semibold">{label}</p>
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="rounded-2xl bg-white p-5">
      <h3 className="text-h3 text-grey-500 mb-3 font-bold">{title}</h3>
      {children}
    </section>
  );
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-0.5">
      <dt className="text-p3 text-grey-400">{label}</dt>
      <dd className="text-p2 text-grey-500">{children}</dd>
    </div>
  );
}

/** "Oct 19 · Jonathan Doodle" */
function noteByline(note: NoteRead): string {
  const day = note.created_at
    ? new Date(note.created_at).toLocaleDateString('en-US', {
        month: 'short',
        day: 'numeric',
      })
    : null;
  return [day, note.author_name?.trim() || 'Unknown author']
    .filter(Boolean)
    .join(' · ');
}

function AddressNotes({ noteChainId }: { noteChainId?: string | null }) {
  const { data = [], isLoading } = useNotes(noteChainId);
  // System notes are auto-generated events, not something a driver wrote.
  const notes = data.filter((note) => !note.is_system).reverse();

  if (isLoading) return null;
  if (!notes.length) {
    return <p className="text-p3 text-grey-400 py-3 text-center">No notes</p>;
  }
  return (
    <ul className="border-grey-300 divide-grey-300 divide-y rounded-2xl border px-4">
      {notes.map((note) => (
        <li key={note.note_id} className="py-3">
          <p className="text-p2 text-grey-500 break-words whitespace-pre-wrap">
            {note.message}
          </p>
          {(note.attachments?.length ?? 0) > 0 && (
            <div className="mt-2 flex flex-wrap gap-2">
              {note.attachments?.map((attachment) => (
                <a
                  key={attachment.url}
                  href={attachment.url}
                  target="_blank"
                  rel="noreferrer"
                  className="block overflow-hidden rounded-lg"
                >
                  <img
                    src={attachment.url}
                    alt={attachment.filename}
                    className="size-16 object-cover"
                    loading="lazy"
                  />
                </a>
              ))}
            </div>
          )}
          <p className="text-p3 text-grey-400 mt-1">{noteByline(note)}</p>
        </li>
      ))}
    </ul>
  );
}

interface AddressPanelProps {
  locationId: string;
  onClose: () => void;
}

export function AddressPanel({ locationId, onClose }: AddressPanelProps) {
  const { data: address, isLoading, isError } = useAddress(locationId);
  const history = useRoutes({
    location_id: locationId,
    route_status: ['Completed'],
    order: 'desc',
    page_size: 200,
  });
  const next = useRoutes({
    location_id: locationId,
    route_status: ['Upcoming'],
    order: 'asc',
    page_size: 1,
  });

  return (
    <SidePanel
      title="Address Details"
      subtitle={
        address && (
          <span
            className={cn(
              'text-p3 mt-1 inline-block rounded-full px-2.5 py-0.5 font-semibold text-white',
              STATUS_COLORS[address.status]
            )}
          >
            Status: {address.status}
          </span>
        )
      }
      closeLabel="Close address panel"
      onClose={onClose}
    >
      {isLoading ? (
        <div className="flex justify-center py-8">
          <Spinner size="sm" />
        </div>
      ) : isError || !address ? (
        <p className="text-p2 text-grey-400 py-8 text-center">
          Couldn&apos;t load this address.
        </p>
      ) : (
        <>
          <div className="flex gap-3">
            <SummaryCard
              value={address.deliveries_this_year ?? 0}
              label="Deliveries This Year"
              image={deliveriesThisYearImg}
            />
            <SummaryCard
              value={address.total_deliveries ?? 0}
              label="Lifetime Deliveries"
              image={lifetimeDeliveriesImg}
            />
          </div>

          <Section title="Address Information">
            <dl className="flex flex-col gap-3">
              <Field label="Address">{address.address}</Field>
              <Field label="School Name / Child Last Name">
                {address.contact_name}
              </Field>
              <Field label="Phone Number">
                {orDash(
                  address.phone_primary && formatPhone(address.phone_primary)
                )}
              </Field>
              {address.phone_secondary && (
                <Field label="Secondary Phone Number">
                  {formatPhone(address.phone_secondary)}
                </Field>
              )}
              <Field label="Guardian Name">
                {orDash(address.guardian_name)}
              </Field>
            </dl>
          </Section>

          <Section title="Delivery Information">
            <dl className="flex flex-col gap-3">
              <Field label="Most Assigned Driver">
                {orDash(address.most_assigned_driver)}
              </Field>
              <Field label="Delivery Group">
                {address.location_group_name}
              </Field>
              <Field label="Number of Children">
                {address.num_children ?? 0}
              </Field>
              <Field label="Number of Boxes">{address.num_boxes ?? 0}</Field>
              <Field label="Food Restrictions">
                {orDash(address.dietary_restrictions)}
              </Field>
              <Field label="Halal">{address.halal ? 'Yes' : 'No'}</Field>
            </dl>
          </Section>

          <Section title="Delivery History">
            <PanelRouteList
              routes={history.data?.items ?? []}
              isLoading={history.isLoading}
              emptyText="No past deliveries"
              editableDriver={false}
            />
          </Section>

          <Section title="Next Assigned Route">
            <PanelRouteList
              routes={next.data?.items ?? []}
              isLoading={next.isLoading}
              emptyText="Not on an upcoming route"
            />
          </Section>

          <Section title="Address Notes">
            <AddressNotes noteChainId={address.note_chain_id} />
          </Section>

          {address.updated_at && (
            <p className="text-p3 text-grey-400 text-center">
              Address last edited on {formatDateTimeAt(address.updated_at)}
            </p>
          )}
        </>
      )}
    </SidePanel>
  );
}
