import { useState } from 'react';

import type { SystemSettingsUpdate } from '@/api/generated/types.gen';
import { Button, Field, FieldLabel, Input, Tag } from '@/common/components';
import { formatPhone } from '@/common/utils';
import { cn } from '@/lib/utils';

import { isBlank, REQUIRED_SETTING_KEYS } from '../settingsFields';
import { useSettingsForm } from '../useSettingsForm';
import { ImportFieldsTable } from './ImportFieldsTable';

interface NumericSetting {
  key: 'boxes_per_car' | 'children_per_box' | 'dropoff_minutes';
  label: string;
  hint: string;
  min: number;
}

/* Minimums mirror the model: boxes_per_car and children_per_box are ge=1
 * (a car holding no boxes cannot hold a route; a zero divisor breaks the box
 * count), dropoff_minutes is ge=0. */
const NUMERIC_SETTINGS: NumericSetting[] = [
  {
    key: 'boxes_per_car',
    label: 'Boxes an average car can hold',
    hint: 'Default: 10 boxes',
    min: 1,
  },
  {
    key: 'children_per_box',
    label: 'Number of children one box can feed',
    hint: 'Default: 2 children per box',
    min: 1,
  },
  {
    key: 'dropoff_minutes',
    label: 'Minutes to drop off at each location',
    hint: 'Default: 3 minutes',
    min: 0,
  },
];

const DISABLED_INPUT_STYLE = 'disabled:opacity-100 disabled:select-none';

const NumericRow = ({ setting }: { setting: NumericSetting }) => {
  const { isEditing, getField, setField, isEdited, fieldErrors } =
    useSettingsForm();
  const value = getField(setting.key);
  // Same rule as the save guard: only a box cleared in this session.
  const error =
    isEditing && isEdited(setting.key) && value == null
      ? 'This field is required'
      : fieldErrors[setting.key];

  return (
    <div className="flex items-start justify-between gap-8">
      <div className="flex flex-col gap-0.5">
        <span className="text-h3 text-grey-500 font-bold">
          {setting.label}
          {setting.min > 0 && <span className="text-red ml-1">*</span>}
        </span>
        <span className="text-p3 text-grey-400">{setting.hint}</span>
      </div>
      <Input
        // Read-only as text: a number input reserves room for spin buttons
        // that a 41px box cannot spare.
        type={isEditing ? 'number' : 'text'}
        min={setting.min}
        aria-label={setting.label}
        disabled={!isEditing}
        className={cn(
          'text-center',
          DISABLED_INPUT_STYLE,
          isEditing
            ? 'w-16'
            : // Figma's read-only Text Box: 41x32, r8. No side padding: the
              // text is centred, so it only costs room for digits.
              'h-8 w-[41px] rounded-[8px] px-0 py-2 leading-4'
        )}
        wrapperClassName="items-end"
        error={error}
        value={value ?? ''}
        onChange={(event) => {
          const next = event.target.value;
          setField(setting.key, next === '' ? null : Number(next));
        }}
      />
    </div>
  );
};

const TextRow = ({
  settingKey,
  label,
  hint,
  placeholder,
  format,
  invalidMessage,
}: {
  settingKey: Extract<
    keyof SystemSettingsUpdate,
    'support_phone' | 'warehouse_location'
  >;
  label: string;
  hint: string;
  placeholder: string;
  format?: (value: string) => string;
  /** Shown in place of the server's wording when it rejects the value. */
  invalidMessage: string;
}) => {
  const { isEditing, getField, setField, isEdited, fieldErrors } =
    useSettingsForm();
  const stored = getField(settingKey) ?? '';
  // The same list drives the asterisk and the save block.
  const required = (REQUIRED_SETTING_KEYS as readonly string[]).includes(
    settingKey
  );
  // Only a field emptied in this session, matching the save guard.
  const error =
    isEditing && required && isEdited(settingKey) && isBlank(stored)
      ? `${label} is required`
      : fieldErrors[settingKey] && invalidMessage;

  return (
    <Field className="max-w-[600px]">
      <div className="flex flex-col gap-0.5">
        <FieldLabel htmlFor={`settings-${settingKey}`} required={required}>
          {label}
        </FieldLabel>
        <span className="text-p3 text-grey-400">{hint}</span>
      </div>
      <Input
        id={`settings-${settingKey}`}
        disabled={!isEditing}
        className={DISABLED_INPUT_STYLE}
        placeholder={isEditing ? placeholder : undefined}
        error={error}
        value={format ? format(stored) : stored}
        onChange={(event) => setField(settingKey, event.target.value || null)}
      />
    </Field>
  );
};

const DeliveryTypesRow = () => {
  const { isEditing, getField, setField } = useSettingsForm();
  const types = getField('delivery_types') ?? [];
  const [draft, setDraft] = useState('');

  const trimmed = draft.trim();
  const duplicate = types.some(
    (type) => type.toLowerCase() === trimmed.toLowerCase()
  );
  const error =
    trimmed && duplicate ? 'Delivery type already exists' : undefined;

  const add = () => {
    if (!trimmed || duplicate) return;
    setField('delivery_types', [...types, trimmed]);
    setDraft('');
  };

  return (
    <div className="flex max-w-[600px] flex-col gap-2">
      <div className="flex flex-col gap-0.5">
        <span className="text-h3 text-grey-500 font-bold">
          Delivery Types<span className="text-red ml-1">*</span>
        </span>
        <span className="text-p3 text-grey-400">
          Customize which Delivery Type categories are shown on routes.
        </span>
      </div>

      {isEditing && (
        <div className="flex items-start gap-4">
          <Input
            aria-label="Add a new delivery type"
            placeholder="Add a new delivery type here"
            value={draft}
            error={error}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                event.preventDefault();
                add();
              }
            }}
          />
          <Button onClick={add} disabled={!trimmed || duplicate}>
            Add type
          </Button>
        </div>
      )}

      <div className={cn('flex flex-wrap gap-2', !isEditing && 'select-none')}>
        {types.map((type) => (
          <Tag
            key={type}
            variant="primary"
            /* Removing the last type would leave the roster with no category
             * to import into, which the API rejects outright. */
            onRemove={
              isEditing && types.length > 1
                ? () =>
                    setField(
                      'delivery_types',
                      types.filter((item) => item !== type)
                    )
                : undefined
            }
          >
            {type}
          </Tag>
        ))}
      </div>
    </div>
  );
};

export const DeliveryDefaultsPanel = () => {
  return (
    <div className="flex flex-col gap-8">
      <div className="flex max-w-[600px] flex-col gap-4">
        {NUMERIC_SETTINGS.map((setting) => (
          <NumericRow key={setting.key} setting={setting} />
        ))}
      </div>

      <TextRow
        settingKey="support_phone"
        label="Support Phone Number"
        hint="This is the default phone number drivers can call for help while delivering."
        placeholder="Enter phone number"
        format={formatPhone}
        invalidMessage="Please enter a valid phone number"
      />

      <TextRow
        settingKey="warehouse_location"
        label="Warehouse Location"
        hint="If enabled for a route in Route Generation, that route will start and end at this address."
        placeholder="Enter address"
        invalidMessage="Please enter a valid address"
      />

      <DeliveryTypesRow />
      <ImportFieldsTable />
    </div>
  );
};
