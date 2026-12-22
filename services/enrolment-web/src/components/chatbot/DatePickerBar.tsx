import {
  useEffect,
  useId,
  useMemo,
  useState,
  type ChangeEvent,
  type FormEvent,
} from 'react';
import {
  Calendar,
  Check,
  ChevronLeft,
  ChevronRight,
  SendHorizontal,
} from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Dropdown, type DropdownOption } from '@/components/ui/Dropdown';

const MONTH_NAMES = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
] as const;

const SHORT_MONTH_NAMES = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
] as const;

const WEEKDAYS = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'] as const;

export interface ParsedIsoDate {
  year: number;
  month: number; // 1..12
  day: number; // 1..31
}

export function daysInMonth(year: number, month: number): number {
  return new Date(year, month, 0).getDate();
}

export function parseIsoDate(iso: string): ParsedIsoDate | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso.trim());
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (year < 1900 || year > 2100) return null;
  if (month < 1 || month > 12) return null;
  if (day < 1 || day > daysInMonth(year, month)) return null;
  return { year, month, day };
}

export function isValidIsoDate(iso: string): boolean {
  return parseIsoDate(iso) !== null;
}

export function toIsoDate(year: number, month: number, day: number): string {
  const mm = String(month).padStart(2, '0');
  const dd = String(day).padStart(2, '0');
  return `${year}-${mm}-${dd}`;
}

export function formatDisplayDate(iso: string): string {
  const parsed = parseIsoDate(iso);
  if (!parsed) return '';
  return `${parsed.day} ${SHORT_MONTH_NAMES[parsed.month - 1]} ${parsed.year}`;
}

interface DatePickerBarProps {
  value: string;
  onChange: (isoDate: string) => void;
  onSend: (isoDate: string) => void;
  onCancelEdit?: () => void;
  isUpdating?: boolean;
  disabled: boolean;
  errorHint?: string | null;
}

export function DatePickerBar({
  value,
  onChange,
  onSend,
  onCancelEdit,
  isUpdating = false,
  disabled,
  errorHint,
}: DatePickerBarProps) {
  const dateInputId = useId();
  const errorId = `${dateInputId}-error`;

  const today = useMemo(() => {
    const now = new Date();
    return {
      year: now.getFullYear(),
      month: now.getMonth() + 1,
      day: now.getDate(),
    };
  }, []);

  const parsed = useMemo(() => parseIsoDate(value), [value]);
  const defaultYear = today.year - 8;

  const [viewYear, setViewYear] = useState<number>(parsed?.year ?? defaultYear);
  const [viewMonth, setViewMonth] = useState<number>(parsed?.month ?? 1);
  const [showGrid, setShowGrid] = useState(true);
  const [dateInputValue, setDateInputValue] = useState<string>(value);
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    setDateInputValue(value);
    setLocalError(null);
  }, [value]);

  useEffect(() => {
    if (parsed) {
      setViewYear(parsed.year);
      setViewMonth(parsed.month);
    }
  }, [parsed?.year, parsed?.month]);

  const years = useMemo(() => {
    const minYear = Math.min(today.year - 30, parsed?.year ?? today.year - 30);
    const maxYear = Math.max(today.year + 1, parsed?.year ?? today.year + 1);
    const list: number[] = [];
    for (let y = maxYear; y >= minYear; y -= 1) {
      list.push(y);
    }
    return list;
  }, [today.year, parsed?.year]);

  const minAllowedYear = years[years.length - 1];
  const maxAllowedYear = years[0];
  const minIso = toIsoDate(minAllowedYear, 1, 1);
  const maxIso = toIsoDate(maxAllowedYear, 12, 31);

  const monthOptions = useMemo<DropdownOption[]>(
    () =>
      MONTH_NAMES.map((name, idx) => ({
        value: String(idx + 1),
        label: name,
      })),
    [],
  );

  const yearOptions = useMemo<DropdownOption[]>(
    () => years.map((y) => ({ value: String(y), label: String(y) })),
    [years],
  );

  const totalDays = daysInMonth(viewYear, viewMonth);
  const firstWeekday = new Date(viewYear, viewMonth - 1, 1).getDay();

  const dayDropdownOptions = useMemo<DropdownOption[]>(
    () => [
      { value: '', label: 'Day' },
      ...Array.from({ length: totalDays }, (_, i) => ({
        value: String(i + 1),
        label: String(i + 1),
      })),
    ],
    [totalDays],
  );

  const calendarCells = useMemo(() => {
    const cells: Array<number | null> = [];
    for (let i = 0; i < firstWeekday; i += 1) {
      cells.push(null);
    }
    for (let d = 1; d <= totalDays; d += 1) {
      cells.push(d);
    }
    while (cells.length % 7 !== 0) {
      cells.push(null);
    }
    return cells;
  }, [firstWeekday, totalDays]);

  function applyMonthYear(nextYear: number, nextMonth: number) {
    setViewYear(nextYear);
    setViewMonth(nextMonth);
    setLocalError(null);
    if (parsed) {
      const clampedDay = Math.min(parsed.day, daysInMonth(nextYear, nextMonth));
      const nextIso = toIsoDate(nextYear, nextMonth, clampedDay);
      setDateInputValue(nextIso);
      onChange(nextIso);
    }
  }

  function stepMonth(delta: number) {
    let nextMonth = viewMonth + delta;
    let nextYear = viewYear;
    if (nextMonth < 1) {
      nextMonth = 12;
      nextYear -= 1;
    } else if (nextMonth > 12) {
      nextMonth = 1;
      nextYear += 1;
    }
    applyMonthYear(nextYear, nextMonth);
  }

  function handleDaySelect(day: number) {
    if (disabled) return;
    const nextIso = toIsoDate(viewYear, viewMonth, day);
    setDateInputValue(nextIso);
    setLocalError(null);
    onChange(nextIso);
  }

  function handleNativeDateChange(e: ChangeEvent<HTMLInputElement>) {
    const raw = e.target.value;
    if (e.target.validity.badInput) {
      setLocalError('Please enter a complete, valid date (YYYY-MM-DD).');
      return;
    }
    if (!raw) {
      setDateInputValue('');
      setLocalError(null);
      onChange('');
      return;
    }
    setDateInputValue(raw);
    const nextParsed = parseIsoDate(raw);
    if (!nextParsed) {
      setLocalError('Please enter a valid calendar date.');
      return;
    }
    if (raw < minIso || raw > maxIso) {
      setLocalError(`Please choose a date between ${minAllowedYear} and ${maxAllowedYear}.`);
      return;
    }
    setLocalError(null);
    setViewYear(nextParsed.year);
    setViewMonth(nextParsed.month);
    onChange(raw);
  }

  const canSubmit = Boolean(parsed) && !localError && dateInputValue === value;

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (disabled) return;
    if (localError) return;
    if (!parsed || dateInputValue !== value) {
      setLocalError('Please select or enter a complete date of birth.');
      return;
    }
    onSend(toIsoDate(parsed.year, parsed.month, parsed.day));
  }

  const canPrevMonth = viewYear > minAllowedYear || (viewYear === minAllowedYear && viewMonth > 1);
  const canNextMonth = viewYear < maxAllowedYear || (viewYear === maxAllowedYear && viewMonth < 12);
  const displayError = localError || errorHint;

  return (
    <div
      data-nature-quiet="true"
      className="mx-auto mb-2.5 max-w-3xl rounded-xl border border-slate-200/85 bg-white/90 px-3 py-2.5 shadow-soft backdrop-blur-md"
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-x-2 gap-y-1 text-xs">
        <div className="flex items-center gap-1.5 font-medium text-slate-700">
          <Calendar className="h-3.5 w-3.5 text-emerald-600" />
          <label htmlFor={dateInputId} className="cursor-pointer">
            Date of birth
          </label>
        </div>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span
            className={`font-medium ${
              parsed && !localError ? 'text-emerald-600' : 'text-slate-400'
            }`}
          >
            {parsed && !localError ? formatDisplayDate(value) : 'Select or type a date'}
          </span>
          <button
            type="button"
            onClick={() => setShowGrid((prev) => !prev)}
            disabled={disabled}
            className="inline-flex min-h-[44px] items-center px-2 text-xs text-slate-500 underline-offset-2 transition hover:text-emerald-700 hover:underline disabled:opacity-50"
          >
            {showGrid ? 'Hide calendar' : 'Show calendar'}
          </button>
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

      {/* Primary native date input + Send/Confirm action */}
      <form
        onSubmit={handleSubmit}
        className="flex flex-col gap-2 sm:flex-row sm:items-center"
      >
        <div className="flex flex-1 flex-wrap items-center gap-2">
          <input
            id={dateInputId}
            type="date"
            aria-label="Date of birth (YYYY-MM-DD)"
            aria-invalid={Boolean(displayError)}
            aria-describedby={displayError ? errorId : undefined}
            value={dateInputValue}
            min={minIso}
            max={maxIso}
            onChange={handleNativeDateChange}
            disabled={disabled}
            className={`nature-date-input min-h-[44px] flex-1 rounded-xl border bg-white px-3 text-base font-medium text-slate-800 shadow-soft transition focus:outline-none focus:ring-2 disabled:opacity-50 sm:max-w-[210px] sm:text-sm ${
              displayError
                ? 'border-amber-400 focus:border-amber-400 focus:ring-amber-300/40'
                : 'border-slate-200/90 hover:border-emerald-300 focus:border-emerald-400 focus:ring-emerald-300/45'
            }`}
          />
          <span className="hidden text-[11px] text-slate-400 sm:inline">
            Type or pick a date
          </span>
        </div>

        <Button
          type="submit"
          size="sm"
          disabled={disabled || !canSubmit}
          className="w-full shrink-0 sm:w-auto"
        >
          {isUpdating ? (
            <>
              <Check className="h-3.5 w-3.5" />
              Confirm
            </>
          ) : (
            <>
              <SendHorizontal className="h-3.5 w-3.5" />
              Send
            </>
          )}
        </Button>
      </form>

      {/* Dropdown controls (Month / Year / Day) */}
      <div className="mt-2 flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          aria-label="Previous month"
          onClick={() => stepMonth(-1)}
          disabled={disabled || !canPrevMonth}
          className="flex h-11 w-11 min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl border border-slate-200/90 bg-white text-slate-600 shadow-soft transition hover:border-emerald-300 hover:text-emerald-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-emerald-300/45 disabled:opacity-40"
        >
          <ChevronLeft className="h-4 w-4" />
        </button>

        <Dropdown
          ariaLabel="Birth month"
          size="sm"
          preferredPlacement="top"
          minMenuWidth={150}
          value={String(viewMonth)}
          onChange={(v) => applyMonthYear(viewYear, Number(v))}
          options={monthOptions}
          disabled={disabled}
          triggerClassName="min-w-[110px] flex-1 sm:flex-none"
        />

        <Dropdown
          ariaLabel="Birth year"
          size="sm"
          preferredPlacement="top"
          minMenuWidth={132}
          searchable
          searchPlaceholder="Type year..."
          value={String(viewYear)}
          onChange={(v) => applyMonthYear(Number(v), viewMonth)}
          options={yearOptions}
          disabled={disabled}
          triggerClassName="w-[96px]"
        />

        <button
          type="button"
          aria-label="Next month"
          onClick={() => stepMonth(1)}
          disabled={disabled || !canNextMonth}
          className="flex h-11 w-11 min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl border border-slate-200/90 bg-white text-slate-600 shadow-soft transition hover:border-emerald-300 hover:text-emerald-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-emerald-300/45 disabled:opacity-40"
        >
          <ChevronRight className="h-4 w-4" />
        </button>

        <Dropdown
          ariaLabel="Birth day"
          size="sm"
          preferredPlacement="top"
          minMenuWidth={112}
          placeholder="Day"
          value={
            parsed && parsed.year === viewYear && parsed.month === viewMonth
              ? String(parsed.day)
              : ''
          }
          onChange={(v) => {
            if (!v) return;
            handleDaySelect(Number(v));
          }}
          options={dayDropdownOptions}
          disabled={disabled}
          triggerClassName="w-[96px]"
        />
      </div>

      {showGrid && (
        <div className="mt-2 rounded-xl border border-slate-200/80 bg-white p-2 shadow-soft">
          <div className="mb-1 grid grid-cols-7 gap-1 text-center">
            {WEEKDAYS.map((wd) => (
              <span
                key={wd}
                className="text-[10px] font-semibold uppercase tracking-wide text-slate-400"
              >
                {wd}
              </span>
            ))}
          </div>
          <div className="grid grid-cols-7 gap-1">
            {calendarCells.map((day, idx) => {
              if (day === null) {
                return <div key={`empty-${idx}`} className="h-11" />;
              }
              const isSelected =
                parsed !== null &&
                parsed.year === viewYear &&
                parsed.month === viewMonth &&
                parsed.day === day;
              const isToday =
                today.year === viewYear &&
                today.month === viewMonth &&
                today.day === day;
              return (
                <button
                  key={day}
                  type="button"
                  onClick={() => handleDaySelect(day)}
                  disabled={disabled}
                  aria-label={`${day} ${MONTH_NAMES[viewMonth - 1]} ${viewYear}`}
                  aria-pressed={isSelected}
                  className={`flex min-h-[44px] w-full items-center justify-center rounded-lg text-xs transition disabled:opacity-40 sm:text-sm ${
                    isSelected
                      ? 'bg-brand-600 font-semibold text-white shadow-sm'
                      : isToday
                        ? 'font-medium text-emerald-700 ring-1 ring-emerald-300 hover:bg-emerald-50'
                        : 'text-slate-700 hover:bg-emerald-50 hover:text-emerald-800'
                  }`}
                >
                  {day}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {displayError && (
        <p id={errorId} role="alert" className="mt-1.5 text-xs font-medium text-amber-700">
          {displayError}
        </p>
      )}
    </div>
  );
}
