// "Model it" on the home page's quiet customers opened this screen on a request
// the server refused: the scenario had no control here, so nothing it needed was
// sent and no answer it gave was drawn.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

import { papi } from "../api";
import { SimulatorScreen } from "./Screens";
import type { PlatformSession } from "../types";

const SESSION: PlatformSession = {
  token: "t", role: "SALES_MANAGER", name: "M. Rao", user_id: "u1",
  organization_id: "org_pie", currency: "INR", timezone: "Asia/Kolkata",
};

afterEach(() => vi.restoreAllMocks());

it("models winning back the quiet customers the home page links here about", async () => {
  vi.spyOn(papi, "simulationScenarios").mockResolvedValue({
    available: [{ scenario: "PRICE_CHANGE" }, { scenario: "CUSTOMER_RECOVERY" }],
    unavailable: [],
  });
  const simulate = vi.spyOn(papi, "simulate").mockResolvedValue({
    scenario: "CUSTOMER_RECOVERY", customers_considered: 3,
    customers_without_recent_trade: 1, recovered_revenue: 5200,
    recovered_profit: null, uncosted_revenue: 5200, assumption_note: "Not a probability.",
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/simulate?scenario=CUSTOMER_RECOVERY"]}>
        <SimulatorScreen session={SESSION} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  expect(await screen.findByText("Customers gone quiet")).toBeTruthy();
  expect(screen.getByRole("radio", { name: "Win back quiet customers" }))
    .toHaveProperty("checked", true);
  expect(simulate).toHaveBeenLastCalledWith(
    "t", { scenario: "CUSTOMER_RECOVERY", recovery_share: 1 });
  expect(screen.getByText(/1 bought nothing in the\s+last twelve months/)).toBeTruthy();
  // No cost on any of it: the profit is not known, which is not a profit of nil.
  expect(screen.getByText("not known")).toBeTruthy();

  fireEvent.change(screen.getByRole("slider"), { target: { value: "50" } });
  await waitFor(() => expect(simulate).toHaveBeenLastCalledWith(
    "t", { scenario: "CUSTOMER_RECOVERY", recovery_share: 0.5 }));
});
