import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';
import { Check, ChevronDown, Search, X } from 'lucide-react';
import { cn } from '@/lib/utils';

export interface DropdownOption {
  value: string;
  label: string;
  badge?: string;
  description?: string;
  searchText?: string;
  disabled?: boolean;
}

export interface DropdownProps {
  value: string;
  onChange: (value: string) => void;
  options: readonly DropdownOption[];
  placeholder?: string;
  id?: string;
  ariaLabel?: string;
  ariaLabelledBy?: string;
  disabled?: boolean;
  error?: boolean;
  searchable?: boolean;
  searchPlaceholder?: string;
  emptyText?: string;
  size?: 'sm' | 'md';
  preferredPlacement?: 'auto' | 'top' | 'bottom';
  minMenuWidth?: number;
  triggerClassName?: string;
  menuClassName?: string;
  renderSelected?: (option: DropdownOption | undefined) => ReactNode;
  onBlur?: () => void;
}

interface MenuCoords {
  left: number;
  width: number;
  maxHeight: number;
  placement: 'top' | 'bottom';
  top?: number;
  bottom?: number;
}

function findNextEnabled(
  options: readonly DropdownOption[],
  startIndex: number,
  direction: 1 | -1,
): number {
  const len = options.length;
  if (len === 0) return -1;
  for (let step = 1; step <= len; step += 1) {
    const idx = (startIndex + direction * step + len) % len;
    if (!options[idx]?.disabled) return idx;
  }
  return -1;
}

function findFirstEnabled(options: readonly DropdownOption[]): number {
  return options.findIndex((o) => !o.disabled);
}

function findLastEnabled(options: readonly DropdownOption[]): number {
  for (let i = options.length - 1; i >= 0; i -= 1) {
    if (!options[i]?.disabled) return i;
  }
  return -1;
}

export function Dropdown({
  value,
  onChange,
  options,
  placeholder = 'Select...',
  id,
  ariaLabel,
  ariaLabelledBy,
  disabled = false,
  error = false,
  searchable = false,
  searchPlaceholder = 'Search...',
  emptyText = 'No matching options',
  size = 'md',
  preferredPlacement = 'auto',
  minMenuWidth,
  triggerClassName,
  menuClassName,
  renderSelected,
  onBlur,
}: DropdownProps) {
  const generatedId = useId();
  const listboxId = `${generatedId}-listbox`;
  const triggerContainerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const typeAheadRef = useRef<{ buffer: string; timer: number | null }>({
    buffer: '',
    timer: null,
  });

  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(-1);
  const [coords, setCoords] = useState<MenuCoords | null>(null);

  const selectedOption = useMemo(
    () => options.find((opt) => opt.value === value),
    [options, value],
  );

  const filteredOptions = useMemo(() => {
    if (!searchable) return options;
    const normalized = query.trim().toLowerCase();
    if (!normalized) return options;
    return options.filter((opt) => {
      const haystack = (
        opt.searchText ??
        `${opt.label} ${opt.badge ?? ''} ${opt.description ?? ''} ${opt.value}`
      ).toLowerCase();
      return haystack.includes(normalized);
    });
  }, [options, query, searchable]);

  const updatePosition = useCallback(() => {
    const triggerEl = triggerRef.current;
    if (!triggerEl || typeof window === 'undefined') return;
    const rect = triggerEl.getBoundingClientRect();
    const vv = window.visualViewport;
    const viewportW = vv?.width ?? window.innerWidth;
    const viewportH = vv?.height ?? window.innerHeight;
    const margin = 8;
    const gap = 6;

    const menuWidth = Math.min(
      Math.max(rect.width, minMenuWidth ?? rect.width),
      viewportW - margin * 2,
    );
    const left = Math.max(margin, Math.min(rect.left, viewportW - menuWidth - margin));

    const spaceAbove = Math.max(0, rect.top - margin - gap);
    const spaceBelow = Math.max(0, viewportH - rect.bottom - margin - gap);
    const needed = Math.min(
      280,
      (searchable ? 54 : 0) + Math.max(1, filteredOptions.length) * 44 + 16,
    );

    let placement: 'top' | 'bottom';
    if (preferredPlacement === 'top') {
      placement = spaceAbove >= 160 || spaceAbove > spaceBelow ? 'top' : 'bottom';
    } else if (preferredPlacement === 'bottom') {
      placement = spaceBelow >= 160 || spaceBelow >= spaceAbove ? 'bottom' : 'top';
    } else {
      placement = spaceBelow >= needed || spaceBelow >= spaceAbove ? 'bottom' : 'top';
    }

    if (placement === 'top') {
      setCoords({
        left,
        width: menuWidth,
        placement: 'top',
        bottom: viewportH - rect.top + gap,
        maxHeight: Math.min(280, Math.max(120, spaceAbove - 6)),
      });
    } else {
      setCoords({
        left,
        width: menuWidth,
        placement: 'bottom',
        top: rect.bottom + gap,
        maxHeight: Math.min(280, Math.max(120, spaceBelow - 6)),
      });
    }
  }, [filteredOptions.length, minMenuWidth, preferredPlacement, searchable]);

  const closeMenu = useCallback(
    (restoreFocus: boolean, notifyBlur = false) => {
      setOpen(false);
      setQuery('');
      setActiveIndex(-1);
      if (restoreFocus) {
        triggerRef.current?.focus();
      }
      if (notifyBlur) {
        onBlur?.();
      }
    },
    [onBlur],
  );

  const openMenu = useCallback(() => {
    if (disabled) return;
    setQuery('');
    const selectedIdx = options.findIndex((o) => o.value === value && !o.disabled);
    setActiveIndex(selectedIdx >= 0 ? selectedIdx : findFirstEnabled(options));
    setOpen(true);
  }, [disabled, options, value]);

  const selectOption = useCallback(
    (opt: DropdownOption) => {
      if (opt.disabled) return;
      onChange(opt.value);
      closeMenu(true, false);
    },
    [closeMenu, onChange],
  );

  // Compute menu coordinates on open and while resizing/scrolling
  useLayoutEffect(() => {
    if (!open) return;
    updatePosition();
    const handleReposition = () => updatePosition();
    const vv = window.visualViewport;
    window.addEventListener('resize', handleReposition, { passive: true });
    window.addEventListener('scroll', handleReposition, true);
    vv?.addEventListener('resize', handleReposition);
    vv?.addEventListener('scroll', handleReposition);
    return () => {
      window.removeEventListener('resize', handleReposition);
      window.removeEventListener('scroll', handleReposition, true);
      vv?.removeEventListener('resize', handleReposition);
      vv?.removeEventListener('scroll', handleReposition);
    };
  }, [open, updatePosition]);

  // Focus search input when searchable menu opens
  useEffect(() => {
    if (open && searchable) {
      const raf = window.requestAnimationFrame(() => {
        searchInputRef.current?.focus();
      });
      return () => window.cancelAnimationFrame(raf);
    }
    return undefined;
  }, [open, searchable]);

  // Keep activeIndex valid when filteredOptions change
  useEffect(() => {
    if (!open) return;
    setActiveIndex((prev) => {
      if (filteredOptions.length === 0) return -1;
      if (prev >= 0 && prev < filteredOptions.length && !filteredOptions[prev]?.disabled) {
        return prev;
      }
      const selectedIdx = filteredOptions.findIndex(
        (o) => o.value === value && !o.disabled,
      );
      return selectedIdx >= 0 ? selectedIdx : findFirstEnabled(filteredOptions);
    });
  }, [filteredOptions, open, value]);

  // Scroll active option into view
  useEffect(() => {
    if (!open || activeIndex < 0) return;
    optionRefs.current[activeIndex]?.scrollIntoView({ block: 'nearest' });
  }, [activeIndex, open]);

  // Outside-click dismissal
  useEffect(() => {
    if (!open) return;
    function handleOutside(event: MouseEvent) {
      const target = event.target as Node | null;
      if (!target) return;
      if (triggerContainerRef.current?.contains(target)) return;
      if (menuRef.current?.contains(target)) return;
      closeMenu(false, true);
    }
    document.addEventListener('mousedown', handleOutside);
    return () => document.removeEventListener('mousedown', handleOutside);
  }, [closeMenu, open]);

  // Cleanup type-ahead timer
  useEffect(() => {
    const state = typeAheadRef.current;
    return () => {
      if (state.timer !== null) {
        window.clearTimeout(state.timer);
      }
    };
  }, []);

  const handleOpenKeyNavigation = (
    event: ReactKeyboardEvent<HTMLElement>,
    allowSpaceSelect: boolean,
  ) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActiveIndex((prev) =>
        prev < 0 ? findFirstEnabled(filteredOptions) : findNextEnabled(filteredOptions, prev, 1),
      );
      return;
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActiveIndex((prev) =>
        prev < 0 ? findLastEnabled(filteredOptions) : findNextEnabled(filteredOptions, prev, -1),
      );
      return;
    }
    if (event.key === 'Home') {
      event.preventDefault();
      setActiveIndex(findFirstEnabled(filteredOptions));
      return;
    }
    if (event.key === 'End') {
      event.preventDefault();
      setActiveIndex(findLastEnabled(filteredOptions));
      return;
    }
    if (event.key === 'Enter' || (allowSpaceSelect && event.key === ' ')) {
      event.preventDefault();
      const target = activeIndex >= 0 ? filteredOptions[activeIndex] : undefined;
      if (target && !target.disabled) {
        selectOption(target);
      }
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      closeMenu(true, false);
      return;
    }
    if (event.key === 'Tab') {
      closeMenu(false, true);
      return;
    }
    if (
      !searchable &&
      event.key.length === 1 &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey
    ) {
      const state = typeAheadRef.current;
      if (state.timer !== null) window.clearTimeout(state.timer);
      state.buffer = `${state.buffer}${event.key.toLowerCase()}`;
      state.timer = window.setTimeout(() => {
        state.buffer = '';
        state.timer = null;
      }, 500);
      const matchIdx = filteredOptions.findIndex(
        (opt) => !opt.disabled && opt.label.toLowerCase().startsWith(state.buffer),
      );
      if (matchIdx >= 0) {
        setActiveIndex(matchIdx);
      }
    }
  };

  const handleTriggerKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return;
    if (!open) {
      if (
        event.key === 'ArrowDown' ||
        event.key === 'ArrowUp' ||
        event.key === 'Enter' ||
        event.key === ' '
      ) {
        event.preventDefault();
        openMenu();
      }
      return;
    }
    handleOpenKeyNavigation(event, true);
  };

  const activeOptionId =
    open && activeIndex >= 0 && filteredOptions[activeIndex]
      ? `${listboxId}-opt-${activeIndex}`
      : undefined;

  const sizeClasses =
    size === 'sm'
      ? 'min-h-[44px] px-3 py-2 text-base sm:text-sm'
      : 'min-h-[44px] px-3.5 py-2 text-base sm:text-sm';

  const listMaxHeight = coords
    ? Math.max(88, coords.maxHeight - (searchable ? 54 : 0) - 14)
    : 220;

  return (
    <div ref={triggerContainerRef} data-nature-quiet="true" className="relative">
      <button
        ref={triggerRef}
        id={id}
        type="button"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listboxId : undefined}
        aria-activedescendant={activeOptionId}
        aria-label={ariaLabel}
        aria-labelledby={ariaLabelledBy}
        aria-invalid={error || undefined}
        disabled={disabled}
        onClick={() => {
          if (open) closeMenu(false, false);
          else openMenu();
        }}
        onKeyDown={handleTriggerKeyDown}
        onBlur={() => {
          if (!open) onBlur?.();
        }}
        className={cn(
          'flex w-full items-center justify-between gap-2 rounded-xl border border-slate-200/90 bg-white/95 text-left font-medium text-slate-800 shadow-soft backdrop-blur-sm transition-all duration-150 hover:border-emerald-300 hover:bg-white focus:outline-none focus-visible:border-emerald-400 focus-visible:ring-2 focus-visible:ring-emerald-300/45 disabled:cursor-not-allowed disabled:bg-slate-50 disabled:text-slate-400 disabled:opacity-55',
          open && 'border-emerald-400 bg-white ring-2 ring-emerald-300/35',
          error &&
            'border-red-400 focus-visible:border-red-400 focus-visible:ring-red-300/40',
          sizeClasses,
          triggerClassName,
        )}
      >
        <span className="min-w-0 flex-1 truncate">
          {renderSelected ? (
            renderSelected(selectedOption)
          ) : selectedOption ? (
            <span className="text-slate-800">{selectedOption.label}</span>
          ) : (
            <span className="font-normal text-slate-400">{placeholder}</span>
          )}
        </span>
        <ChevronDown
          aria-hidden="true"
          className={cn(
            'h-4 w-4 shrink-0 text-slate-400 transition-transform duration-200',
            open && 'rotate-180 text-emerald-600',
          )}
        />
      </button>

      {open &&
        coords &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={menuRef}
            data-nature-quiet="true"
            data-placement={coords.placement}
            style={{
              position: 'fixed',
              left: coords.left,
              width: coords.width,
              top: coords.top,
              bottom: coords.bottom,
              maxHeight: coords.maxHeight,
            }}
            className={cn(
              'nature-dropdown-menu z-[70] flex flex-col overflow-hidden rounded-xl border border-emerald-200/80 bg-white/95 p-1.5 shadow-elevated ring-1 ring-slate-900/5 backdrop-blur-md',
              menuClassName,
            )}
          >
            {searchable && (
              <div className="relative mb-1.5 shrink-0 px-0.5">
                <Search
                  aria-hidden="true"
                  className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400"
                />
                <input
                  ref={searchInputRef}
                  type="text"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  onKeyDown={(e) => handleOpenKeyNavigation(e, false)}
                  placeholder={searchPlaceholder}
                  aria-label={searchPlaceholder}
                  aria-controls={listboxId}
                  aria-activedescendant={activeOptionId}
                  className="min-h-[44px] w-full rounded-lg border border-slate-200 bg-slate-50/80 py-2 pl-9 pr-9 text-base text-slate-800 placeholder:text-slate-400 transition focus:border-emerald-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-emerald-300/40"
                />
                {query && (
                  <button
                    type="button"
                    aria-label="Clear search"
                    onClick={() => {
                      setQuery('');
                      searchInputRef.current?.focus();
                    }}
                    className="absolute right-1.5 top-1/2 flex h-8 w-8 -translate-y-1/2 items-center justify-center rounded-md text-slate-400 transition hover:bg-slate-200/70 hover:text-slate-600"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
            )}

            <div
              id={listboxId}
              role="listbox"
              aria-label={ariaLabel}
              aria-labelledby={ariaLabelledBy}
              style={{ maxHeight: listMaxHeight }}
              className="overflow-y-auto overscroll-contain pr-0.5"
            >
              {filteredOptions.length === 0 ? (
                <div className="px-3 py-4 text-center text-xs text-slate-500">
                  {emptyText}
                </div>
              ) : (
                filteredOptions.map((opt, idx) => {
                  const isSelected = opt.value === value;
                  const isActive = idx === activeIndex;
                  return (
                    <button
                      key={`${opt.value}-${idx}`}
                      ref={(el) => {
                        optionRefs.current[idx] = el;
                      }}
                      id={`${listboxId}-opt-${idx}`}
                      type="button"
                      role="option"
                      aria-selected={isSelected}
                      disabled={opt.disabled}
                      onMouseEnter={() => {
                        if (!opt.disabled) setActiveIndex(idx);
                      }}
                      onClick={() => selectOption(opt)}
                      className={cn(
                        'flex min-h-[44px] w-full items-center gap-2 rounded-lg px-3 py-2.5 text-left transition-colors',
                        size === 'sm' ? 'text-xs' : 'text-sm',
                        opt.disabled
                          ? 'cursor-not-allowed text-slate-400 opacity-60'
                          : isSelected
                            ? 'bg-brand-50/90 font-semibold text-brand-800'
                            : isActive
                              ? 'bg-emerald-50/90 text-slate-900'
                              : 'text-slate-800 hover:bg-emerald-50/90',
                        isSelected && isActive && 'bg-emerald-50/90 text-brand-900',
                      )}
                    >
                      {opt.badge && (
                        <span
                          className={cn(
                            'shrink-0 rounded-md px-1.5 py-0.5 font-mono text-[11px] font-semibold',
                            isSelected
                              ? 'bg-white text-brand-700 ring-1 ring-brand-200'
                              : 'bg-slate-100 text-slate-700',
                          )}
                        >
                          {opt.badge}
                        </span>
                      )}
                      <span className="min-w-0 flex-1 truncate">
                        <span>{opt.label}</span>
                        {opt.description && (
                          <span className="ml-1.5 text-[11px] font-normal text-slate-500">
                            {opt.description}
                          </span>
                        )}
                      </span>
                      {isSelected && (
                        <Check
                          aria-hidden="true"
                          className="ml-auto h-3.5 w-3.5 shrink-0 text-emerald-600"
                        />
                      )}
                    </button>
                  );
                })
              )}
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}
