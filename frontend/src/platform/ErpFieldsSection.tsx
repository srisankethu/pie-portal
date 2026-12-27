/** Settings: which of the ERP's own quote fields a salesperson is shown.
 *
 * An administrator can add any field to a quote in their ERP, and some
 * businesses keep the expected cost or the margin in one. Nothing here can tell
 * that field from a quote type, so none of them reaches the sales desk until an
 * owner says so. The count and the sample value are what that is decided on: a
 * name like `UD_Field_07` says nothing.
 *
 * Each switch saves by itself, as the approval policy above it does. A list of
 * rows and not a grid for the reason `QuoteFieldsSection` gives: its length is
 * the shape of one ERP's quote form, not the size of the business.
 */
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";
import { useCallback, useEffect, useState } from "react";

import { FIELD_LABEL } from "../erpFieldLabels";
import { papi } from "./api";
import { EmptyState, ErrorState, LoadingState, Meta, SectionHeader, StatusChip, TOUCH } from "./kit";
import type { ErpField } from "./types";
import { Bp } from "./ui";

export function ErpFieldsSection({ token }: { token: string }) {
  const [fields, setFields] = useState<ErpField[] | null>(null);
  const [canManage, setCanManage] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const r = await papi.getErpFields(token);
      setFields(r.fields);
      setCanManage(r.can_manage);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [token]);

  useEffect(() => { void load(); }, [load]);

  const show = async (key: string, on: boolean) => {
    if (!fields) return;
    setSaving(key);
    try {
      const r = await papi.showErpFields(token, fields
        .filter((f) => (f.key === key ? on : f.shown_to_sales)).map((f) => f.key));
      setFields(r.fields);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(null);
    }
  };

  return (
    <Bp className="st-section">
      <SectionHeader
        level="widget"
        title="ERP fields shown to sales"
        sub={<>
          The fields your ERP adds to its own quotes. Managers and owners see all
          of them. A salesperson sees none until it is switched on here, because
          one of them may hold a cost or a margin. Owner only.
        </>}
        actions={canManage || !fields ? undefined : (
          <StatusChip label="Read-only" tone="neutral"
                      tip="Managers see what an owner chose. Changing it is an owner's call." />
        )}
      />
      {fields === null && error && <ErrorState error={error} onRetry={() => void load()} />}
      {fields === null && !error && <LoadingState rows={2} />}
      {fields && error && <ErrorState title="Not saved" error={error} />}
      {fields?.length === 0 && (
        <EmptyState
          title="No extra fields on your ERP's quotes"
          reason="None of the quotes read so far carries a field of your own. One will be listed here after the sync that brings it, switched off."
        />
      )}
      {fields && fields.length > 0 && (
        <Stack divider={<Divider />}>
          {fields.map((f) => {
            const name = FIELD_LABEL[f.key] ?? f.key;
            return (
              <Stack key={f.key} direction="row" spacing={2} useFlexGap
                     sx={{ alignItems: "center", justifyContent: "space-between", py: 1 }}>
                <Stack sx={{ minWidth: 0 }}>
                  <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>
                    {name}
                  </Typography>
                  <Meta>
                    {f.quotes === 0 ? "On no quote now"
                      : `On ${f.quotes} ${f.quotes === 1 ? "quote" : "quotes"}, for example “${f.example}”`}
                    {name === f.key ? "" : ` · ${f.key}`}
                  </Meta>
                </Stack>
                <FormControlLabel
                  sx={{ ...TOUCH, mr: 0, flexShrink: 0 }}
                  control={
                    <Switch
                      size="small" checked={f.shown_to_sales}
                      disabled={!canManage || saving !== null}
                      onChange={(e) => void show(f.key, e.target.checked)}
                      slotProps={{ input: { "aria-label": `Shown to sales: ${name}` } }}
                    />
                  }
                  label={<Typography variant="body2">Shown to sales</Typography>}
                />
              </Stack>
            );
          })}
        </Stack>
      )}
    </Bp>
  );
}
