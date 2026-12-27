/** Where the company is and what it charges, as the owner setting it sees it. */
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { CompanySection } from "./CompanySection";
import { papi } from "./api";
import type { CompanyDetails, CompanySettings } from "./types";

const UNSET: CompanySettings = {
  company: { currency: "USD", timezone: null, country: null,
             sales_tax_label: "Sales tax", sales_tax_rate: null },
  timezone_in_use: "Asia/Kolkata", can_manage: true,
};
const said = (details: Partial<CompanyDetails>): CompanySettings => ({
  ...UNSET, company: { ...UNSET.company, ...details } });

const draw = (onTimezone = vi.fn()) => {
  render(<ThemeProvider theme={createTheme()}>
    <CompanySection token="" onTimezone={onTimezone} /></ThemeProvider>);
  return onTimezone;
};
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => { vi.restoreAllMocks(); });

it("says whose clock a company that set nothing is running on", async () => {
  vi.spyOn(papi, "getCompany").mockResolvedValue(UNSET);
  draw();
  expect(await screen.findByText("Not set. Days are measured in Asia/Kolkata.")).toBeInTheDocument();
  expect(screen.getByText(/Not set\. A quote line with no rate in the books/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save company" })).toBeDisabled();
});

it("sends a percentage as a ratio, and tells the shell the zone moved", async () => {
  vi.spyOn(papi, "getCompany").mockResolvedValue(UNSET);
  const put = vi.spyOn(papi, "updateCompany").mockResolvedValue({
    ...said({ timezone: "America/Chicago", country: "US", sales_tax_rate: 0.0825 }),
    timezone_in_use: "America/Chicago" });
  const onTimezone = draw();
  await screen.findByLabelText("Time zone");
  type("Time zone", "America/Chicago");
  type("Country code", "us");
  expect(screen.getByText("United States")).toBeInTheDocument();
  type("Sales tax rate, %", "8.25");
  fireEvent.click(screen.getByRole("button", { name: "Save company" }));
  await waitFor(() => expect(put).toHaveBeenCalledWith("", {
    timezone: "America/Chicago", country: "US",
    sales_tax_label: "Sales tax", sales_tax_rate: 0.0825 }));
  await waitFor(() => expect(onTimezone).toHaveBeenCalledWith("America/Chicago"));
  expect(screen.getByLabelText("Sales tax rate, %")).toHaveValue("8.25");
});

it("tells a blank rate from 0, and will not send one that is not a percentage", async () => {
  vi.spyOn(papi, "getCompany").mockResolvedValue(said({ sales_tax_rate: 0.05 }));
  const put = vi.spyOn(papi, "updateCompany").mockRejectedValue(new Error("Not today."));
  draw();
  await screen.findByLabelText("Sales tax rate, %");
  type("Sales tax rate, %", "abc");
  expect(screen.getByRole("button", { name: "Save company" })).toBeDisabled();
  for (const [typed, sent] of [["0", 0], ["", null]] as const) {
    type("Sales tax rate, %", typed);
    fireEvent.click(screen.getByRole("button", { name: "Save company" }));
    await waitFor(() => expect(put).toHaveBeenLastCalledWith(
      "", expect.objectContaining({ sales_tax_rate: sent })));
    // Refused, so what was typed is still there to be tried again.
    expect(await screen.findByText("Not today.")).toBeInTheDocument();
    expect(screen.getByLabelText("Sales tax rate, %")).toHaveValue(typed);
  }
});

it("lets a manager read it and not change it", async () => {
  vi.spyOn(papi, "getCompany").mockResolvedValue({ ...UNSET, can_manage: false });
  draw();
  expect(await screen.findByText("Read-only")).toBeInTheDocument();
  expect(screen.getByLabelText("Time zone")).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Save company" })).not.toBeInTheDocument();
});
