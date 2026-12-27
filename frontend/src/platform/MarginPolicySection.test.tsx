/** The margin policy form, on an organization that has left some of it undecided. */
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { MarginPolicySection } from "./AdminScreens";
import { papi } from "./api";
import type { MarginPolicy, PolicyField } from "./types";

const field = (over: Partial<PolicyField> & Pick<PolicyField, "field" | "kind" | "value">,
): PolicyField => ({
  label: over.field, help: "", default: over.value, overridden: false, ...over });

const RATE = field({ field: "effective_tax_rate", label: "Effective tax rate",
                     kind: "optional_ratio", value: null });
const HIDE = field({ field: "carrying_rate_is_published",
                     label: "Hide monthly holding cost from salespeople",
                     kind: "flag", value: true });

const policy = (...fields: PolicyField[]): MarginPolicy => ({
  version: "ci_1", default_version: "ci_1", currency: "INR", updated_at: null, fields });

const draw = (p: MarginPolicy) => render(
  <ThemeProvider theme={createTheme()}>
    <MarginPolicySection token="" policy={p} fixed={null} canManage onSaved={() => {}} />
  </ThemeProvider>);

const save = () => screen.getByRole("button", { name: "Save margin policy" });

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(papi, "listConnections").mockResolvedValue({ connections: [] } as never);
});

// Two rates start out undecided, and the form read an empty box as a mistake.
// So on every organization that had not set both, nothing on it could be saved.
it("saves one setting while another is still undecided", async () => {
  const patch = vi.spyOn(papi, "updateMarginPolicy")
    .mockResolvedValue({ margin_policy: policy(RATE, HIDE), note: "Saved." });
  draw(policy(RATE, HIDE));
  expect(screen.queryByRole("alert")).toBeNull();
  fireEvent.click(screen.getByRole("switch", { name: /Hide monthly holding cost/ }));
  expect(save()).toBeEnabled();
  fireEvent.click(save());
  await waitFor(() =>
    expect(patch).toHaveBeenCalledWith("", { carrying_rate_is_published: false }));
});

it("reads and writes an undecided rate as a percentage, and empties it again", async () => {
  const set = { ...RATE, value: 0.25, overridden: true };
  const patch = vi.spyOn(papi, "updateMarginPolicy")
    .mockResolvedValue({ margin_policy: policy(set), note: "Saved." });
  draw(policy(set));
  const box = screen.getByRole("spinbutton", { name: /Effective tax rate/ });
  expect(box).toHaveValue(25);
  expect(screen.getByRole("button", { name: "reset to not set" })).toBeInTheDocument();

  fireEvent.change(box, { target: { value: "30" } });
  fireEvent.click(save());
  await waitFor(() => expect(patch).toHaveBeenLastCalledWith("", { effective_tax_rate: 0.3 }));

  await waitFor(() => expect(save()).toBeEnabled());
  fireEvent.change(box, { target: { value: "" } });
  fireEvent.click(save());
  await waitFor(() =>
    expect(patch).toHaveBeenLastCalledWith("", { clear: ["effective_tax_rate"] }));
});
