/** Settings: where the company is, and what sales tax it charges.
 *
 * Three facts that every figure is read under and that no screen could change.
 * A company whose ERP reports no time zone ran on the deployment's, and one that
 * charges no GST had it added to every quote.
 *
 * Saved together with one button, unlike the switches elsewhere on this page: a
 * tax name without its rate is half an answer, and moving the time zone is not
 * something to do by brushing a control.
 */
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import { useCallback, useEffect, useMemo, useState } from "react";

import { timeZones } from "../region";
import { papi } from "./api";
import { ErrorState, LoadingState, SectionHeader, StatusChip, TOUCH } from "./kit";
import type { CompanySettings } from "./types";
import { Bp } from "./ui";

interface Draft { timezone: string; country: string; label: string; percent: string }

const draftOf = ({ company: c }: CompanySettings): Draft => ({
  timezone: c.timezone ?? "",
  country: c.country ?? "",
  label: c.sales_tax_label,
  // 0.0825 is 8.25, and binary floating point says 8.250000000000002.
  percent: c.sales_tax_rate === null ? "" : String(Number((c.sales_tax_rate * 100).toFixed(4))),
});

function countryName(code: string): string | null {
  try {
    const name = new Intl.DisplayNames(["en"], { type: "region" }).of(code);
    return name && name !== code ? name : null;
  } catch {
    return null;    // half-typed
  }
}

export function CompanySection({ token, onTimezone }: {
  token: string;
  onTimezone: (zone: string) => void;
}) {
  const [saved, setSaved] = useState<CompanySettings | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await papi.getCompany(token);
      setSaved(r);
      setDraft(draftOf(r));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [token]);

  useEffect(() => { void load(); }, [load]);

  const set = (patch: Partial<Draft>) => {
    setDone(false);
    setDraft((d) => d && { ...d, ...patch });
  };

  const canManage = saved?.can_manage ?? false;
  const dirty = saved !== null && draft !== null
    && JSON.stringify(draft) !== JSON.stringify(draftOf(saved));
  const percent = draft?.percent.trim() ?? "";
  const badPercent = percent !== "" && !(Number(percent) >= 0 && Number(percent) < 100);
  const country = draft?.country.trim().toUpperCase() ?? "";
  const zones = useMemo(() => timeZones(saved?.company.timezone ?? ""),
                        [saved?.company.timezone]);

  const save = async () => {
    if (!draft) return;
    setBusy(true);
    try {
      const r = await papi.updateCompany(token, {
        timezone: draft.timezone || null,
        country: country || null,
        sales_tax_label: draft.label,
        sales_tax_rate: percent === "" ? null : Number((Number(percent) / 100).toFixed(6)),
      });
      setSaved(r);
      setDraft(draftOf(r));
      setError(null);
      setDone(true);
      onTimezone(r.timezone_in_use);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Bp className="st-section">
      <SectionHeader
        level="widget"
        title="Company"
        sub={<>
          Where the company is and what sales tax it charges.
          {saved && ` Every amount is in ${saved.company.currency}, which was chosen at sign-up and does not change.`}
          {" "}Owner only.
        </>}
        actions={canManage || !saved ? undefined : (
          <StatusChip label="Read-only" tone="neutral"
                      tip="Managers see what an owner set. Changing it is an owner's call." />
        )}
      />
      {!draft && error && <ErrorState error={error} onRetry={() => void load()} />}
      {!draft && !error && <LoadingState rows={2} />}
      {saved && draft && (
        <Stack spacing={2.5} sx={{ pt: 1 }}>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2.5}>
            <TextField
              select size="small" label="Time zone" fullWidth disabled={!canManage}
              value={draft.timezone} onChange={(e) => set({ timezone: e.target.value })}
              slotProps={{ select: { native: true }, inputLabel: { shrink: true } }}
              helperText={draft.timezone
                ? "Decides which day, month and year an order falls in. Figures already worked out move at the next sync."
                : `Not set. Days are measured in ${saved.timezone_in_use.replaceAll("_", " ")}.`}
            >
              <option value="">Not set</option>
              {zones.map((z) => <option key={z} value={z}>{z.replaceAll("_", " ")}</option>)}
            </TextField>
            <TextField
              size="small" label="Country code" fullWidth disabled={!canManage}
              value={draft.country} onChange={(e) => set({ country: e.target.value.toUpperCase() })}
              slotProps={{ htmlInput: { maxLength: 2, autoCapitalize: "characters" } }}
              helperText={country === ""
                ? "Two letters, for example US or DE. Screens that apply one country's law stay closed until it is set."
                : countryName(country) ?? "Two letters, for example US or DE."}
            />
          </Stack>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2.5}>
            <TextField
              size="small" label="Sales tax name" fullWidth disabled={!canManage}
              value={draft.label} onChange={(e) => set({ label: e.target.value })}
              helperText="As it appears on a quote, for example VAT."
            />
            <TextField
              size="small" label="Sales tax rate, %" fullWidth disabled={!canManage}
              value={draft.percent} onChange={(e) => set({ percent: e.target.value })}
              error={badPercent}
              slotProps={{ htmlInput: { inputMode: "decimal" } }}
              helperText={badPercent ? "A percentage from 0 up to 100, or blank."
                : percent === ""
                  ? "Not set. A quote line with no rate in the books is totalled without tax, and the quote says so."
                  : "For a quote line with no rate in the books. 0 means no tax is charged."}
            />
          </Stack>
          {canManage && (
            <Button variant="contained" size="small" sx={{ ...TOUCH, alignSelf: "flex-start" }}
                    onClick={() => void save()} loading={busy} loadingPosition="start"
                    disabled={!dirty || badPercent}>
              Save company
            </Button>
          )}
          {error && <ErrorState title="Not saved" error={error} busy={busy}
                                onRetry={() => void save()} />}
          {done && !dirty && <Alert severity="success">Saved.</Alert>}
        </Stack>
      )}
    </Bp>
  );
}
