// @vitest-environment happy-dom
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';

import { SettingsFormProvider } from '../SettingsFormProvider';
import { useSettingsForm } from '../useSettingsForm';
import { DeliveryDefaultsPanel } from './DeliveryDefaultsPanel';

vi.mock('@/api/system-settings', () => ({
  useSystemSettings: () => ({
    data: {
      boxes_per_car: 10,
      warehouse_location: '123 Main Street',
      import_fields: [
        { key: 'notes', label: 'Notes', data_type: 'Text' },
        {
          key: 'address',
          label: 'Address',
          data_type: 'Address',
          builtin: true,
        },
      ],
    },
    isLoading: false,
  }),
  useUpdateSystemSettings: () => ({ isPending: false }),
}));

function EditControls() {
  const { isEditing, startEditing, cancelEditing } = useSettingsForm();
  return isEditing ? (
    <button onClick={cancelEditing}>Cancel</button>
  ) : (
    <button onClick={startEditing}>Edit</button>
  );
}

afterEach(cleanup);

it('locks delivery defaults in view mode and unlocks editable fields in edit mode', async () => {
  const user = userEvent.setup();
  render(
    <SettingsFormProvider>
      <EditControls />
      <DeliveryDefaultsPanel />
    </SettingsFormProvider>
  );

  const fields = [
    screen.getByLabelText<HTMLInputElement>('Boxes an average car can hold'),
    screen.getByLabelText<HTMLInputElement>(/Warehouse Location/),
    screen.getByLabelText<HTMLInputElement>('Column name for Notes'),
  ];
  const builtin = screen.getByLabelText<HTMLInputElement>(
    'Column name for Address'
  );

  for (const field of [...fields, builtin]) expect(field.disabled).toBe(true);

  await user.click(screen.getByRole('button', { name: 'Edit' }));
  for (const field of fields) {
    expect(field.disabled).toBe(false);
    expect(field.readOnly).toBe(false);
  }
  expect(builtin.readOnly).toBe(true);

  await user.click(screen.getByRole('button', { name: 'Cancel' }));
  for (const field of [...fields, builtin]) expect(field.disabled).toBe(true);
});
