import { Check, Users } from 'lucide-react';

export type GenderOption = 'Male' | 'Female' | 'Other';

export const GENDER_OPTIONS: readonly GenderOption[] = ['Male', 'Female', 'Other'];

interface GenderPickerBarProps {
  currentValue?: string;
  onSelect: (gender: GenderOption) => void;
  onCancelEdit?: () => void;
  disabled: boolean;
  errorHint?: string | null;
}

export function GenderPickerBar({
  currentValue,
  onSelect,
  onCancelEdit,
  disabled,
  errorHint,
}: GenderPickerBarProps) {
  return (
    <div className="mx-auto mb-2.5 max-w-3xl rounded-xl border border-slate-200/80 bg-slate-50/90 px-3 py-2.5 shadow-sm backdrop-blur-sm">
      <div className="mb-1.5 flex items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-1.5 font-medium text-slate-700">
          <Users className="h-3.5 w-3.5 text-brand-500" />
          <span>Gender</span>
        </div>
        <div className="flex items-center gap-2.5">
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
              className="text-xs text-slate-500 underline-offset-2 transition hover:text-slate-700 hover:underline disabled:opacity-50"
            >
              Cancel
            </button>
          )}
        </div>
      </div>

      <div className="grid grid-cols-3 gap-2">
        {GENDER_OPTIONS.map((option) => {
          const isCurrent = currentValue === option;
          return (
            <button
              key={option}
              type="button"
              onClick={() => onSelect(option)}
              disabled={disabled}
              aria-pressed={isCurrent}
              className={`flex items-center justify-center gap-1.5 rounded-lg border px-3 py-2 text-sm font-medium shadow-sm transition active:scale-[0.98] disabled:opacity-50 ${
                isCurrent
                  ? 'border-brand-500 bg-brand-50 text-brand-700 ring-1 ring-brand-500/30'
                  : 'border-slate-200 bg-white text-slate-700 hover:border-brand-400 hover:bg-brand-50/60 hover:text-brand-700'
              }`}
            >
              {isCurrent && <Check className="h-3.5 w-3.5" />}
              {option}
            </button>
          );
        })}
      </div>

      {errorHint && (
        <p className="mt-1.5 text-xs text-amber-700">{errorHint}</p>
      )}
    </div>
  );
}
