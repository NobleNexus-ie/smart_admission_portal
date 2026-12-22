import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ArrowLeft, Check, Pencil, SendHorizontal, Users } from 'lucide-react';
import { Button } from '@/components/ui/Button';

export type GenderOption = 'Male' | 'Female' | 'Other';

export const GENDER_OPTIONS: readonly GenderOption[] = ['Male', 'Female', 'Other'];

export const OTHER_GENDER_PRESETS: ReadonlyArray<{ label: string; value: string }> = [
  { label: 'Non-binary', value: 'Non-binary' },
  { label: 'Prefer not to say', value: 'Prefer not to say' },
  { label: 'Transgender', value: 'Transgender' },
  { label: 'Genderfluid', value: 'Genderfluid' },
  { label: 'Genderqueer', value: 'Genderqueer' },
  { label: 'Agender', value: 'Agender' },
  { label: 'Intersex', value: 'Intersex' },
  { label: 'Third gender', value: 'Third gender' },
  { label: 'Keep as Other', value: 'Other' },
];

const CANONICAL_GENDER_MAP: Readonly<Record<string, string>> = {
  male: 'Male',
  female: 'Female',
  other: 'Other',
  'non-binary': 'Non-binary',
  nonbinary: 'Non-binary',
  'non binary': 'Non-binary',
  'prefer not to say': 'Prefer not to say',
  transgender: 'Transgender',
  trans: 'Transgender',
  genderfluid: 'Genderfluid',
  'gender fluid': 'Genderfluid',
  genderqueer: 'Genderqueer',
  agender: 'Agender',
  intersex: 'Intersex',
  'third gender': 'Third gender',
};

export function formatManualGenderValue(raw: string): string {
  const cleaned = raw.replace(/\s+/g, ' ').trim();
  if (!cleaned) return '';
  if (/^other\s*[:(]/i.test(cleaned)) return cleaned;
  const canonical = CANONICAL_GENDER_MAP[cleaned.toLowerCase()];
  if (canonical) return canonical;
  return `Other: ${cleaned}`;
}

type PickerMode = 'primary' | 'other' | 'manual';

interface GenderPickerBarProps {
  currentValue?: string;
  onSelect: (gender: string) => void;
  onCancelEdit?: () => void;
  onManualModeChange?: (isManual: boolean) => void;
  disabled: boolean;
  errorHint?: string | null;
}

export function GenderPickerBar({
  currentValue,
  onSelect,
  onCancelEdit,
  onManualModeChange,
  disabled,
  errorHint,
}: GenderPickerBarProps) {
  const [mode, setMode] = useState<PickerMode>('primary');
  const [customValue, setCustomValue] = useState('');
  const manualInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    onManualModeChange?.(mode === 'manual');
    return () => {
      onManualModeChange?.(false);
    };
  }, [mode, onManualModeChange]);

  useEffect(() => {
    if (mode === 'manual') {
      setTimeout(() => manualInputRef.current?.focus(), 0);
    }
  }, [mode]);

  const isOtherCurrent =
    Boolean(currentValue) && currentValue !== 'Male' && currentValue !== 'Female';

  function handlePrimaryClick(option: GenderOption) {
    if (disabled) return;
    if (option === 'Other') {
      setMode('other');
      return;
    }
    onSelect(option);
  }

  function handleManualSubmit(e: FormEvent) {
    e.preventDefault();
    const formatted = formatManualGenderValue(customValue);
    if (disabled || !formatted) return;
    onSelect(formatted);
  }

  return (
    <div
      data-nature-quiet="true"
      className="mx-auto mb-2.5 max-w-3xl rounded-xl border border-slate-200/85 bg-white/90 px-3 py-2.5 shadow-soft backdrop-blur-md"
    >
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-2 font-medium text-slate-700">
          {mode !== 'primary' ? (
            <button
              type="button"
              onClick={() => setMode(mode === 'manual' ? 'other' : 'primary')}
              disabled={disabled}
              className="inline-flex min-h-[44px] items-center gap-1 px-1 text-xs font-medium text-slate-600 transition hover:text-brand-600 disabled:opacity-50"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              Back
            </button>
          ) : (
            <Users className="h-3.5 w-3.5 text-brand-500" />
          )}
          <span>
            {mode === 'primary'
              ? 'Gender'
              : mode === 'other'
                ? 'Choose an option under Other'
                : 'Enter gender manually'}
          </span>
        </div>
        <div className="flex items-center gap-2">
          {currentValue && (
            <span className="font-medium text-slate-500">
              Current: {currentValue}
            </span>
          )}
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

      {mode === 'primary' && (
        <div className="grid grid-cols-3 gap-2">
          {GENDER_OPTIONS.map((option) => {
            const isCurrent =
              option === 'Other' ? isOtherCurrent : currentValue === option;
            return (
              <button
                key={option}
                type="button"
                onClick={() => handlePrimaryClick(option)}
                disabled={disabled}
                aria-pressed={isCurrent}
                className={`flex min-h-[44px] items-center justify-center gap-1.5 rounded-xl border px-3 py-2 text-sm font-medium shadow-sm transition active:scale-[0.98] disabled:opacity-50 ${
                  isCurrent
                    ? 'border-brand-500 bg-brand-50 text-brand-700 ring-1 ring-brand-500/30'
                    : 'border-slate-200 bg-white text-slate-700 hover:border-brand-400 hover:bg-brand-50/60 hover:text-brand-700'
                }`}
              >
                {isCurrent && <Check className="h-3.5 w-3.5 shrink-0" />}
                {option}
              </button>
            );
          })}
        </div>
      )}

      {mode === 'other' && (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
          {OTHER_GENDER_PRESETS.map((preset) => {
            const isCurrent = currentValue === preset.value;
            return (
              <button
                key={preset.value}
                type="button"
                onClick={() => onSelect(preset.value)}
                disabled={disabled}
                aria-pressed={isCurrent}
                className={`flex min-h-[44px] items-center justify-center gap-1.5 rounded-xl border px-2.5 py-2 text-center text-xs font-medium leading-tight shadow-sm transition active:scale-[0.98] disabled:opacity-50 sm:text-sm ${
                  isCurrent
                    ? 'border-brand-500 bg-brand-50 text-brand-700 ring-1 ring-brand-500/30'
                    : 'border-slate-200 bg-white text-slate-700 hover:border-brand-400 hover:bg-brand-50/60 hover:text-brand-700'
                }`}
              >
                {isCurrent && <Check className="h-3.5 w-3.5 shrink-0" />}
                <span>{preset.label}</span>
              </button>
            );
          })}
          <button
            type="button"
            onClick={() => setMode('manual')}
            disabled={disabled}
            className="flex min-h-[44px] items-center justify-center gap-1.5 rounded-xl border border-dashed border-slate-300 bg-white px-2.5 py-2 text-center text-xs font-medium leading-tight text-slate-700 shadow-sm transition hover:border-brand-400 hover:bg-brand-50/60 hover:text-brand-700 active:scale-[0.98] disabled:opacity-50 sm:text-sm"
          >
            <Pencil className="h-3.5 w-3.5 shrink-0" />
            <span>Type manually</span>
          </button>
        </div>
      )}

      {mode === 'manual' && (
        <form onSubmit={handleManualSubmit} className="flex flex-wrap items-center gap-2 sm:flex-nowrap">
          <input
            ref={manualInputRef}
            type="text"
            aria-label="Custom gender"
            value={customValue}
            onChange={(e) => setCustomValue(e.target.value)}
            placeholder="Enter gender (e.g. Two-Spirit, Demiboy)..."
            disabled={disabled}
            className="min-h-[44px] w-full min-w-0 rounded-xl border border-slate-200/90 bg-white/95 px-3 py-2 text-base text-slate-900 shadow-soft transition focus:border-emerald-400 focus:outline-none focus:ring-2 focus:ring-emerald-300/45 disabled:opacity-50 sm:flex-1"
          />
          <Button
            type="submit"
            size="sm"
            disabled={disabled || !customValue.trim()}
          >
            <SendHorizontal className="h-3.5 w-3.5" />
            Send
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setMode('other')}
            disabled={disabled}
          >
            Back
          </Button>
        </form>
      )}

      {errorHint && (
        <p className="mt-1.5 text-xs text-amber-700">{errorHint}</p>
      )}
    </div>
  );
}
