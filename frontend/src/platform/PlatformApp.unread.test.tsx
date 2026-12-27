/** What the shell does when there is no decision list to show.
 *
 * Every route used to be replaced by one error whenever `GET /decisions` did
 * not answer, and the server refuses it by plan: so the day a trial ended, the
 * quote desk and Setup went with it, under a banner saying they carry on.
 *
 * Mounted rather than read as source, because the fault was in what the shell
 * drew and every piece of it was right on its own. The screens are stand-ins;
 * what is under test is which of them is on the page.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import PlatformApp from "./PlatformApp";
import { papi, savePlatformSession } from "./api";
import type { PlatformSession } from "./types";

vi.mock("../QuoteWorkspace", () => ({ default: () => <p>the quote workspace</p> }));

const SESSION: PlatformSession = {
  token: "", role: "OWNER", name: "S. Menon", user_id: "u1",
  organization_id: "org_pie", currency: "INR", timezone: "Asia/Kolkata",
};
const REFUSED = Object.assign(
  new Error("This needs the Commercial Intelligence plan."), { status: 403 });
const FAILED = Object.assign(new Error("The server did not answer."), { status: 502 });

beforeAll(() => {
  class RO { observe() {} unobserve() {} disconnect() {} }
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = RO;
});

beforeEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  savePlatformSession(SESSION);
  // Nothing here reaches a server: what a test does not name never answers.
  for (const key of Object.keys(papi) as (keyof typeof papi)[]) {
    if (typeof papi[key] === "function") {
      vi.spyOn(papi, key as "me").mockReturnValue(new Promise(() => {}) as never);
    }
  }
  vi.spyOn(papi, "listApprovals").mockResolvedValue(
    { requests: [], pending_for_me: 0 } as never);
  vi.spyOn(papi, "unrecordedQuotes").mockRejectedValue(REFUSED);
});

function open(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <ThemeProvider theme={createTheme()}>
      <QueryClientProvider client={client}>
        <SnackbarProvider>
          <MemoryRouter initialEntries={[path]}><PlatformApp /></MemoryRouter>
        </SnackbarProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

describe("no decision list", () => {
  it.each([["the plan refuses it", REFUSED], ["the read failed", FAILED]])(
    "leaves quoting alone when %s", async (_why, error) => {
      vi.spyOn(papi, "listDecisions").mockRejectedValue(error);
      open("/quotes");
      expect(await screen.findByText("the quote workspace")).toBeInTheDocument();
      expect(screen.queryByText(/could not be loaded/i)).not.toBeInTheDocument();
    });

  it("names the plan on Today, and does not call it a failure or an empty morning", async () => {
    vi.spyOn(papi, "listDecisions").mockRejectedValue(REFUSED);
    open("/");
    expect(await screen.findByText("Decisions are not part of your plan")).toBeInTheDocument();
    expect(await screen.findByText("No approval is waiting")).toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded|did not load/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/no decision is open/i)).not.toBeInTheDocument();
  });

  it("still says a failed read is a failure on the screens that needed it", async () => {
    vi.spyOn(papi, "listDecisions").mockRejectedValue(FAILED);
    open("/decisions");
    expect(await screen.findByText("Decisions could not be loaded")).toBeInTheDocument();
    expect(screen.queryByText("No decisions match this filter")).not.toBeInTheDocument();
  });

  it("asks again when told to, and shows the list once there is one", async () => {
    vi.spyOn(papi, "listDecisions")
      .mockRejectedValueOnce(REFUSED).mockResolvedValue([]);
    open("/decisions");
    fireEvent.click(await screen.findByRole("button", { name: "Check again" }));
    await waitFor(() =>
      expect(screen.queryByText("Decisions are not part of your plan")).not.toBeInTheDocument());
    expect(await screen.findByText("No decisions match this filter")).toBeInTheDocument();
  });
});
