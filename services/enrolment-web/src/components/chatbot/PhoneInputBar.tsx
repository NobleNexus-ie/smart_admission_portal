import { useMemo, type ChangeEvent, type FormEvent, type RefObject } from 'react';
import { Check, Pencil, Phone, SendHorizontal } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Dropdown, type DropdownOption } from '@/components/ui/Dropdown';
import {
  PHONE_COUNTRIES,
  formatInternationalDisplay,
  formatNationalDigits,
  getPhoneCountryByIso,
  isValidLengthForCountry,
  normalizeNationalDigits,
  parsePastedInternational,
  toE164,
} from '@/lib/phoneCountries';

export interface PhoneConfirmState {
  e164: string;
  display: string;
  countryIso: string;
  digits: string;
  needsBackendConfirm: boolean;
  mismatchReason?: string | null;
}

interface PhoneInputBarProps {
  countryIso: string;
  digits: string;
  onChangeCountry: (iso: string) => void;
  onChangeDigits: (digits: string) => void;
  onSend: (e164: string, display: string) => void;
  confirmState: PhoneConfirmState | null;
  onConfirm: () => void;
  onEdit: () => void;
  onCancelEdit?: () => void;
  disabled: boolean;
  errorHint?: string | null;
  inputRef?: RefObject<HTMLInputElement>;
}

export function PhoneInputBar({
  countryIso,
  digits,
  onChangeCountry,
  onChangeDigits,
  onSend,
  confirmState,
  onConfirm,
  onEdit,
  onCancelEdit,
  disabled,
  errorHint,
  inputRef,
}: PhoneInputBarProps) {
  const countryOptions = useMemo<DropdownOption[]>(
    () =>
      PHONE_COUNTRIES.map((c) => ({
        value: c.iso,
        label: c.name,
        badge: `${c.iso} +${c.dialCode}`,
        searchText: `${c.iso} +${c.dialCode} ${c.dialCode} ${c.name} ${c.demonyms.join(' ')}`,
      })),
    [],
  );

  if (confirmState) {
    return (
      <div
        data-nature-quiet="true"
        className="mx-auto mb-2.5 max-w-3xl rounded-xl border border-emerald-200/80 bg-emerald-50/75 px-3.5 py-2.5 shadow-soft backdrop-blur-md"
      >
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex min-w-0 items-center gap-2.5">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-emerald-100 text-emerald-700">
              <Phone className="h-4 w-4" />
            </div>
            <div className="min-w-0">
              <p className="text-xs font-semibold text-slate-900">
                Is this the right number?
              </p>
              {confirmState.mismatchReason && (
                <p className="mt-0.5 text-[11px] text-amber-800">
                  {confirmState.mismatchReason}
                </p>
              )}
              <div className="mt-0.5 flex flex-wrap items-center gap-2">
                <span className="text-sm font-bold text-slate-900">
                  {confirmState.display}
                </span>
                <span className="rounded-md bg-white/90 px-1.5 py-0.5 font-mono text-[11px] text-slate-600 ring-1 ring-slate-200">
                  {confirmState.e164}
                </span>
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              size="sm"
              onClick={onConfirm}
              disabled={disabled}
            >
              <Check className="h-3.5 w-3.5" />
              Confirm
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={onEdit}
              disabled={disabled}
            >
              <Pencil className="h-3.5 w-3.5" />
              Edit
            </Button>
          </div>
        </div>
      </div>
    );
  }

  const country = getPhoneCountryByIso(countryIso);
  const formattedDigits = formatNationalDigits(digits, country);
  const isValid = isValidLengthForCountry(digits, country);
  const lengthLabel =
    country.minLength === country.maxLength
      ? `${country.maxLength}`
      : `${country.minLength}–${country.maxLength}`;

  function handleDigitsChange(e: ChangeEvent<HTMLInputElement>) {
    const raw = e.target.value;
    if (raw.trim().startsWith('+')) {
      const parsed = parsePastedInternational(raw);
      if (parsed) {
        onChangeCountry(parsed.country.iso);
        onChangeDigits(parsed.digits);
        return;
      }
    }
    onChangeDigits(normalizeNationalDigits(raw, country));
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (disabled || !isValid) return;
    onSend(toE164(digits, country), formatInternationalDisplay(digits, country));
  }

  return (
    <div
      data-nature-quiet="true"
      className="mx-auto mb-2.5 max-w-3xl rounded-xl border border-slate-200/85 bg-white/90 px-3 py-2.5 shadow-soft backdrop-blur-md"
    >
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-1.5 font-medium text-slate-700">
          <Phone className="h-3.5 w-3.5 text-emerald-600" />
          <span>Emergency contact phone</span>
        </div>
        <div className="flex items-center gap-2">
          <span
            className={`font-medium ${
              isValid ? 'text-emerald-600' : 'text-slate-400'
            }`}
          >
            {digits.length}/{lengthLabel} digits
          </span>
          {onCancelEdit && (
            <button
              type="button"
              onClick={onCancelEdit}
              disabled={disabled}
              className="inline-flex min-h-[44px] items-center px-2 text-xs text-slate-500 underline-offset-2 transition hover:text-slate-700 hover:underline disabled:opacity-50"
            >
              Cancel
            </button>
          )}
        </div>
      </div>

      <form onSubmit={handleSubmit} className="flex flex-col gap-2 sm:flex-row sm:items-center">
        <Dropdown
          ariaLabel="Country dial code"
          value={country.iso}
          onChange={(nextIso) => {
            const nextCountry = getPhoneCountryByIso(nextIso);
            onChangeCountry(nextCountry.iso);
            onChangeDigits(normalizeNationalDigits(digits, nextCountry));
          }}
          options={countryOptions}
          searchable
          searchPlaceholder="Search country, ISO, or +code..."
          emptyText="No matching country"
          size="sm"
          preferredPlacement="top"
          minMenuWidth={272}
          disabled={disabled}
          triggerClassName="w-full sm:w-48"
          renderSelected={(opt) =>
            opt ? (
              <span className="flex min-w-0 items-center gap-1.5">
                <span className="shrink-0 rounded-md bg-emerald-50 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-emerald-700 ring-1 ring-emerald-200/70">
                  {opt.badge}
                </span>
                <span className="truncate text-xs font-medium text-slate-700">
                  {opt.label}
                </span>
              </span>
            ) : (
              <span className="text-slate-400">Country</span>
            )
          }
        />

        <div className="flex min-w-0 flex-1 items-center gap-2">
          <input
            ref={inputRef}
            type="tel"
            inputMode="numeric"
            aria-label="Phone number"
            value={formattedDigits}
            onChange={handleDigitsChange}
            placeholder={country.placeholder}
            disabled={disabled}
            className="min-h-[44px] min-w-0 flex-1 rounded-xl border border-slate-200/90 bg-white/95 px-3 py-2 text-base text-slate-900 shadow-soft transition focus:border-emerald-400 focus:outline-none focus:ring-2 focus:ring-emerald-300/45 disabled:opacity-50"
          />
          <Button
            type="submit"
            size="sm"
            disabled={disabled || !isValid}
            className="shrink-0"
          >
            <SendHorizontal className="h-3.5 w-3.5" />
            Send
          </Button>
        </div>
      </form>

      {errorHint && (
        <p className="mt-1.5 text-xs text-amber-700">{errorHint}</p>
      )}
    </div>
  );
}
