/** Which ERP fields the sales desk is shown, as the person deciding sees it. */
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { ErpFieldsSection } from "./ErpFieldsSection";
import { papi } from "./api";
import type { ErpField } from "./types";

const COST: ErpField = {
  key: "UD_Field_07", quotes: 214, example: "361.13", shown_to_sales: false };
const TYPE: ErpField = {
  key: "cf_quote_type", quotes: 1, example: "Tender", shown_to_sales: true };

const draw = () => render(
  <ThemeProvider theme={createTheme()}><ErpFieldsSection token="" /></ThemeProvider>);

beforeEach(() => { vi.restoreAllMocks(); });

it("gives the count and a value, because a name does not say it is a cost", async () => {
  vi.spyOn(papi, "getErpFields").mockResolvedValue({ fields: [COST, TYPE], can_manage: true });
  draw();
  expect(await screen.findByText("UD_Field_07")).toBeInTheDocument();
  expect(screen.getByText(/On 214 quotes, for example “361\.13”/)).toBeInTheDocument();
  expect(screen.getByRole("switch", { name: "Shown to sales: UD_Field_07" })).not.toBeChecked();
  expect(screen.getByRole("switch", { name: "Shown to sales: Quote type" })).toBeChecked();
});

it("sends the whole set, and leaves the switch alone when it is refused", async () => {
  vi.spyOn(papi, "getErpFields").mockResolvedValue({ fields: [COST, TYPE], can_manage: true });
  const put = vi.spyOn(papi, "showErpFields").mockRejectedValue(new Error("Not today."));
  draw();
  fireEvent.click(await screen.findByRole("switch", { name: "Shown to sales: UD_Field_07" }));
  await waitFor(() => expect(put).toHaveBeenCalledWith("", ["UD_Field_07", "cf_quote_type"]));
  expect(await screen.findByText("Not today.")).toBeInTheDocument();
  expect(screen.getByRole("switch", { name: "Shown to sales: UD_Field_07" })).not.toBeChecked();
});

it("lets a manager read it and not change it", async () => {
  vi.spyOn(papi, "getErpFields").mockResolvedValue({ fields: [TYPE], can_manage: false });
  draw();
  expect(await screen.findByText("Read-only")).toBeInTheDocument();
  expect(screen.getByRole("switch", { name: "Shown to sales: Quote type" })).toBeDisabled();
});
