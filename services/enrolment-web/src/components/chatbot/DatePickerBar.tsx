import { useEffect, useMemo, useState, type FormEvent } from 'react';
import {
  Calendar,
  Check,
  ChevronLeft,
  ChevronRight,
  SendHorizontal,
} from 'lucide-react';
import { Button } from '@/components/ui/Button';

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

  const totalDays = daysInMonth(viewYear, viewMonth);
  const firstWeekday = new Date(viewYear, viewMonth - 1, 1).getDay();

  const dayOptions = useMemo(() => {
    return Array.from({ length: totalDays }, (_, i) => i + 1);
  }, [totalDays]);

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
    if (parsed) {
      const clampedDay = Math.min(parsed.day, daysInMonth(nextYear, nextMonth));
      onChange(toIsoDate(nextYear, nextMonth, clampedDay));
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
    onChange(toIsoDate(viewYear, viewMonth, day));
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (disabled || !parsed) return;
    onSend(toIsoDate(parsed.year, parsed.month, parsed.day));
  }

  const minAllowedYear = years[years.length - 1];
  const maxAllowedYear = years[0];
  const canPrevMonth = viewYear > minAllowedYear || (viewYear === minAllowedYear && viewMonth > 1);
  const canNextMonth = viewYear < maxAllowedYear || (viewYear === maxAllowedYear && viewMonth < 12);

  return (
    <div className="mx-auto mb-2.5 max-w-3xl rounded-xl border border-slate-200/80 bg-slate-50/90 px-3 py-2.5 shadow-sm backdrop-blur-sm">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-1.5 font-medium text-slate-700">
          <Calendar className="h-3.5 w-3.5 text-brand-500" />
          <span>Date of birth</span>
        </div>
        <div className="flex items-center gap-2.5">
          <span
            className={`font-medium ${
              parsed ? 'text-emerald-600' : 'text-slate-400'
            }`}
          >
            {parsed ? formatDisplayDate(value) : 'Select a date'}
          </span>
          <button
            type="button"
            onClick={() => setShowGrid((prev) => !prev)}
            disabled={disabled}
            className="text-xs text-slate-500 underline-offset-2 transition hover:text-brand-600 hover:underline disabled:opacity-50"
          >
            {showGrid ? 'Hide calendar' : 'Show calendar'}
          </button>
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

      <form
        onSubmit={handleSubmit}
        className="flex flex-col gap-2 sm:flex-row sm:items-center"
      >
        <div className="flex flex-1 flex-wrap items-center gap-1.5">
          <button
            type="button"
            aria-label="Previous month"
            onClick={() => stepMonth(-1)}
            disabled={disabled || !canPrevMonth}
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 shadow-sm transition hover:border-brand-300 hover:text-brand-600 disabled:opacity-40"
          >
            <ChevronLeft className="h-4 w-4" />
          </button>

          <select
            aria-label="Birth month"
            value={viewMonth}
            onChange={(e) => applyMonthYear(viewYear, Number(e.target.value))}
            disabled={disabled}
            className="min-w-[116px] flex-1 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs font-medium text-slate-700 shadow-sm transition focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-400/20 disabled:opacity-50 sm:flex-none"
          >
            {MONTH_NAMES.map((name, idx) => (
              <option key={name} value={idx + 1}>
                {name}
              </option>
            ))}
          </select>

          <select
            aria-label="Birth year"
            value={viewYear}
            onChange={(e) => applyMonthYear(Number(e.target.value), viewMonth)}
            disabled={disabled}
            className="w-20 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs font-medium text-slate-700 shadow-sm transition focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-400/20 disabled:opacity-50"
          >
            {years.map((y) => (
              <option key={y} value={y}>
                {y}
              </option>
            ))}
          </select>

          <button
            type="button"
            aria-label="Next month"
            onClick={() => stepMonth(1)}
            disabled={disabled || !canNextMonth}
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 shadow-sm transition hover:border-brand-300 hover:text-brand-600 disabled:opacity-40"
          >
            <ChevronRight className="h-4 w-4" />
          </button>

          <select
            aria-label="Birth day"
            value={
              parsed && parsed.year === viewYear && parsed.month === viewMonth
                ? parsed.day
                : ''
            }
            onChange={(e) => {
              const raw = e.target.value;
              if (!raw) return;
              handleDaySelect(Number(raw));
            }}
            disabled={disabled}
            className="w-20 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs font-medium text-slate-700 shadow-sm transition focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-400/20 disabled:opacity-50"
          >
            <option value="">Day</option>
            {dayOptions.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </div>

        <Button
          type="submit"
          size="sm"
          disabled={disabled || !parsed}
          className="shrink-0"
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

      {showGrid && (
        <div className="mt-2 rounded-lg border border-slate-200/80 bg-white p-2 shadow-sm">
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
                return <div key={`empty-${idx}`} className="h-7" />;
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
                  className={`flex h-7 items-center justify-center rounded-md text-xs transition disabled:opacity-40 ${
                    isSelected
                      ? 'bg-brand-600 font-semibold text-white shadow-sm'
                      : isToday
                        ? 'font-medium text-brand-700 ring-1 ring-brand-300 hover:bg-brand-50'
                        : 'text-slate-700 hover:bg-brand-50 hover:text-brand-700'
                  }`}
                >
                  {day}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {errorHint && (
        <p className="mt-1.5 text-xs text-amber-700">{errorHint}</p>
      )}
    </div>
  );
}
