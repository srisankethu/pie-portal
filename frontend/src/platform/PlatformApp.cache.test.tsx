/** What the next person to use this browser is shown.
 *
 * The screens keep their rows in one query cache that belongs to the page, so
 * it outlived the session: a salesperson signing in after an owner was drawn
 * the owner's margins until each screen had asked again.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { act, render, screen, waitFor } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, expect, it, vi } from "vitest";

import PlatformApp from "./PlatformApp";
import { clearPlatformSession, papi, savePlatformSession } from "./api";
import type { PlatformSession } from "./types";

vi.mock("../QuoteWorkspace", () => ({ default: () => <p>the quote workspace</p> }));

const OWNER: PlatformSession = {
  token: "", role: "OWNER", name: "S. Menon", user_id: "u1",
  organization_id: "org_pie", currency: "INR", timezone: "Asia/Kolkata",
};
const KEY = "pie_platform_session";
const ROWS = ["insight", "margins"];

beforeAll(() => {
  class RO { observe() {} unobserve() {} disconnect() {} }
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = RO;
});

beforeEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  savePlatformSession(OWNER);
  for (const key of Object.keys(papi) as (keyof typeof papi)[]) {
    if (typeof papi[key] === "function") {
      vi.spyOn(papi, key as "me").mockReturnValue(new Promise(() => {}) as never);
    }
  }
});

async function ownerAtWork() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <ThemeProvider theme={createTheme()}>
      <QueryClientProvider client={client}>
        <SnackbarProvider>
          <MemoryRouter initialEntries={["/quotes"]}><PlatformApp /></MemoryRouter>
        </SnackbarProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  await screen.findByText("the quote workspace");
  client.setQueryData(ROWS, { cost: 361.13 });
  return client;
}

/** What another tab's write looks like from this one. */
const elsewhere = () => act(() => {
  window.dispatchEvent(new StorageEvent("storage",
    { key: KEY, newValue: localStorage.getItem(KEY) }));
});

it("drops every row the screens read when the session ends", async () => {
  const client = await ownerAtWork();
  clearPlatformSession();
  elsewhere();
  await waitFor(() => expect(client.getQueryData(ROWS)).toBeUndefined());
});

it("drops them when somebody else signs in from another tab", async () => {
  const client = await ownerAtWork();
  savePlatformSession({ ...OWNER, role: "SALESPERSON", name: "R. Nair", user_id: "u2" });
  elsewhere();
  await waitFor(() => expect(client.getQueryData(ROWS)).toBeUndefined());
});

it("keeps them when the same person's other tab saves the session again", async () => {
  const client = await ownerAtWork();
  savePlatformSession(OWNER);
  elsewhere();
  expect(client.getQueryData(ROWS)).toEqual({ cost: 361.13 });
});
