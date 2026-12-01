import type { ReactNode } from 'react';

import ClosePanelIcon from '@/assets/icons/right-panel-close.svg?react';

interface SidePanelProps {
  title: ReactNode;
  /** Rendered under the title (a date line, a status tag). */
  subtitle?: ReactNode;
  closeLabel: string;
  onClose: () => void;
  children: ReactNode;
}

/** Right-hand panel floating over the page, shared by the route group and
 * address detail panels. */
export function SidePanel({
  title,
  subtitle,
  closeLabel,
  onClose,
  children,
}: SidePanelProps) {
  return (
    <aside className="border-grey-300 bg-grey-200 shadow-harsh fixed top-0 right-0 z-40 h-screen w-[430px] overflow-y-auto border-l">
      <div className="flex flex-col gap-4 p-6">
        <div className="flex items-start justify-between">
          <div>
            <h2 className="text-h1 text-grey-500 font-bold">{title}</h2>
            {subtitle}
          </div>
          <button
            type="button"
            aria-label={closeLabel}
            onClick={onClose}
            className="border-grey-300 flex size-9 items-center justify-center rounded-full border bg-white text-blue-300"
          >
            <ClosePanelIcon className="size-4" />
          </button>
        </div>
        {children}
      </div>
    </aside>
  );
}
