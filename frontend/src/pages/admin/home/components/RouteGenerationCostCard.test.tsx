// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import { AxiosError } from 'axios';
import { afterEach, describe, expect, it } from 'vitest';

import { useAuthStore } from '@/api/authStore';
import type { BillingCostsResponse } from '@/api/generated';
import axiosClient from '@/lib/axiosClient';

import { RouteGenerationCostCard } from './RouteGenerationCostCard';

const originalAdapter = axiosClient.defaults.adapter;
const clients: QueryClient[] = [];
afterEach(() => {
  cleanup();
  clients.forEach((client) => client.clear());
  clients.length = 0;
  axiosClient.defaults.adapter = originalAdapter;
  useAuthStore.setState({ accessToken: null });
});

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <RouteGenerationCostCard />
    </QueryClientProvider>
  );
}

const costs: BillingCostsResponse = {
  project_id: 'food4kids',
  invoice_month: '2026-10',
  currency: 'CAD',
  month_to_date_cost: 5,
  year_to_date_cost: 123.45,
  all_time_cost: 456.78,
  monthly_credit_allowance: 30,
  gross_cost: 6,
  credits: -1,
  budget_amount: null,
  budget_currency: null,
  budget_display_name: null,
  budget_scope: null,
  data_as_of: '2026-10-25T15:00:00Z',
};

function respond(data: BillingCostsResponse) {
  axiosClient.defaults.adapter = async (config) => ({
    data,
    status: 200,
    statusText: 'OK',
    headers: {},
    config,
  });
}

describe('Route generation cost integration', () => {
  it('requests the billing endpoint and displays yearly rather than monthly spend', async () => {
    const urls: string[] = [];
    let authorization: unknown;
    useAuthStore.setState({ accessToken: 'test-admin-token' });
    axiosClient.defaults.adapter = async (config) => {
      urls.push(config.url ?? '');
      authorization = config.headers.get('Authorization');
      return {
        data: {
          ...costs,
          all_time_cost: config.url?.includes('include_history=true')
            ? costs.all_time_cost
            : null,
        },
        status: 200,
        statusText: 'OK',
        headers: {},
        config,
      };
    };
    renderCard();

    expect(await screen.findByText(/CAD\s+123\.45/)).toBeDefined();
    expect(urls).toEqual([expect.stringMatching(/\/api\/billing\/costs$/)]);
    expect(authorization).toBe('Bearer test-admin-token');
    expect(
      screen.getByText(
        `YTD as of ${new Date().toLocaleDateString('en-US', {
          month: 'short',
          day: 'numeric',
          year: 'numeric',
        })}`
      )
    ).toBeDefined();
    expect(screen.queryByText(/CAD\s+5\.00/)).toBeNull();

    fireEvent.click(
      screen.getByRole('button', { name: /change route generation cost view/i })
    );
    fireEvent.click(await screen.findByRole('button', { name: 'All Time' }));
    expect(await screen.findByText(/CAD\s+456\.78/)).toBeDefined();
    expect(urls[1]).toMatch(/\/api\/billing\/costs\?include_history=true$/);
  });

  it.each([
    [6, 20, false],
    [30, 100, true],
    [31, 100, true],
  ])(
    'shows monthly gross spend of %s and switches to all-time spend',
    async (grossCost, fill, exhausted) => {
      respond({ ...costs, gross_cost: grossCost });
      renderCard();
      fireEvent.click(
        screen.getByRole('button', {
          name: /change route generation cost view/i,
        })
      );
      fireEvent.click(
        await screen.findByRole('button', { name: 'Month to Date' })
      );

      const meter = await screen.findByRole('progressbar', {
        name: 'Monthly free credits used',
      });
      expect(meter.getAttribute('aria-valuenow')).toBe(String(fill));
      expect(meter.className.includes(':bg-red')).toBe(exhausted);
      expect(
        screen.getByText(`CAD ${grossCost.toFixed(2)} / CAD 30.00`)
      ).toBeDefined();
      expect(screen.getByText('Resets on Nov 1, 2026')).toBeDefined();

      fireEvent.click(
        screen.getByRole('button', {
          name: /change route generation cost view/i,
        })
      );
      fireEvent.click(await screen.findByRole('button', { name: 'All Time' }));
      expect(await screen.findByText(/CAD\s+456\.78/)).toBeDefined();
      expect(screen.queryByRole('progressbar')).toBeNull();
    }
  );

  it('shows an unavailable state when the history query returns no all-time cost', async () => {
    respond({ ...costs, all_time_cost: null });
    renderCard();
    expect(await screen.findByText(/CAD\s+123\.45/)).toBeDefined();

    fireEvent.click(
      screen.getByRole('button', { name: /change route generation cost view/i })
    );
    fireEvent.click(await screen.findByRole('button', { name: 'All Time' }));

    expect(await screen.findByText('Cost unavailable.')).toBeDefined();
    expect(screen.queryByText(/CAD\s+123\.45/)).toBeNull();
  });

  it('renders zero without crashing when the export has no currency or usage', async () => {
    respond({ ...costs, currency: '', year_to_date_cost: 0, data_as_of: null });
    renderCard();
    expect(await screen.findByText('0.00')).toBeDefined();
  });

  it('shows loading until the request resolves', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    axiosClient.defaults.adapter = async (config) => {
      await pending;
      return {
        data: costs,
        status: 200,
        statusText: 'OK',
        headers: {},
        config,
      };
    };
    renderCard();
    expect(screen.getByRole('status', { name: 'Loading' })).toBeDefined();
    release();
    expect(await screen.findByText(/CAD\s+123\.45/)).toBeDefined();
  });

  it('shows an unavailable state on failure and retries the real query', async () => {
    axiosClient.defaults.adapter = async () => {
      throw new AxiosError('Unavailable');
    };
    renderCard();
    expect(await screen.findByText('Cost unavailable.')).toBeDefined();
    expect(screen.queryByText('0.00')).toBeNull();

    respond(costs);
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(screen.queryByText('Cost unavailable.')).toBeNull()
    );
    expect(await screen.findByText(/CAD\s+123\.45/)).toBeDefined();
  });
});
