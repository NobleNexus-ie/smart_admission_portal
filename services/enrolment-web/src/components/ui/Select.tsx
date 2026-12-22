import {
  forwardRef,
  useCallback,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type FocusEvent,
  type SelectHTMLAttributes,
} from 'react';
import { Dropdown, type DropdownOption } from '@/components/ui/Dropdown';

interface Option {
  value: string;
  label: string;
}

interface SelectProps extends SelectHTMLAttributes<HTMLSelectElement> {
  label?: string;
  error?: string;
  options: Option[];
  placeholder?: string;
  searchable?: boolean;
  searchPlaceholder?: string;
  preferredPlacement?: 'auto' | 'top' | 'bottom';
}

const nativeSelectValueDescriptor =
  typeof HTMLSelectElement !== 'undefined'
    ? Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')
    : undefined;

function setNativeSelectValue(el: HTMLSelectElement, nextValue: string) {
  if (nativeSelectValueDescriptor?.set) {
    nativeSelectValueDescriptor.set.call(el, nextValue);
  } else {
    el.value = nextValue;
  }
}

export const Select = forwardRef<HTMLSelectElement, SelectProps>(
  (
    {
      className,
      label,
      error,
      options,
      placeholder,
      id,
      searchable,
      searchPlaceholder,
      preferredPlacement = 'auto',
      value,
      defaultValue,
      onChange,
      onBlur,
      disabled,
      required,
      ...props
    },
    ref,
  ) => {
    const generatedId = useId();
    const selectId = id || props.name || generatedId;
    const labelId = label ? `${selectId}-label` : undefined;
    const nativeSelectRef = useRef<HTMLSelectElement | null>(null);

    const isControlled = value !== undefined;
    const [uncontrolledValue, setUncontrolledValue] = useState<string>(() =>
      String(defaultValue ?? ''),
    );

    const mergedRef = useCallback(
      (node: HTMLSelectElement | null) => {
        nativeSelectRef.current = node;
        if (typeof ref === 'function') {
          ref(node);
        } else if (ref) {
          ref.current = node;
        }
      },
      [ref],
    );

    // Intercept programmatic value mutations (e.g. react-hook-form reset / setValue)
    // so the custom Dropdown stays synchronized with the hidden native <select>.
    useLayoutEffect(() => {
      const el = nativeSelectRef.current;
      if (!el || isControlled || !nativeSelectValueDescriptor?.get || !nativeSelectValueDescriptor?.set) {
        return;
      }

      const nativeGet = nativeSelectValueDescriptor.get;
      const nativeSet = nativeSelectValueDescriptor.set;

      Object.defineProperty(el, 'value', {
        configurable: true,
        enumerable: true,
        get() {
          return nativeGet.call(this);
        },
        set(nextVal: string) {
          nativeSet.call(this, nextVal);
          setUncontrolledValue(String(nextVal ?? ''));
        },
      });

      setUncontrolledValue(String(nativeGet.call(el) ?? ''));

      return () => {
        delete (el as unknown as Record<string, unknown>).value;
      };
    }, [isControlled, options]);

    const currentValue = isControlled ? String(value ?? '') : uncontrolledValue;

    const dropdownOptions = useMemo<DropdownOption[]>(() => {
      const mapped = options.map((opt) => ({
        value: opt.value,
        label: opt.label,
      }));
      if (placeholder && !required) {
        return [{ value: '', label: placeholder }, ...mapped];
      }
      return mapped;
    }, [options, placeholder, required]);

    const effectiveSearchable = searchable ?? dropdownOptions.length >= 10;

    const handleDropdownChange = (nextValue: string) => {
      const el = nativeSelectRef.current;
      if (el) {
        setNativeSelectValue(el, nextValue);
      }
      if (!isControlled) {
        setUncontrolledValue(nextValue);
      }
      if (onChange && el) {
        onChange({
          target: el,
          currentTarget: el,
          type: 'change',
        } as ChangeEvent<HTMLSelectElement>);
      }
    };

    const handleDropdownBlur = () => {
      const el = nativeSelectRef.current;
      if (onBlur && el) {
        onBlur({
          target: el,
          currentTarget: el,
          type: 'blur',
        } as FocusEvent<HTMLSelectElement>);
      }
    };

    return (
      <div className="w-full">
        {label && (
          <label id={labelId} htmlFor={selectId} className="field-label">
            {label}
            {required && <span className="ml-0.5 text-red-500">*</span>}
          </label>
        )}
        <div className="relative w-full">
          <select
            ref={mergedRef}
            id={undefined}
            value={value}
            defaultValue={defaultValue}
            onChange={onChange}
            onBlur={onBlur}
            disabled={disabled}
            required={required}
            tabIndex={-1}
            aria-hidden="true"
            className="pointer-events-none absolute inset-0 h-full w-full opacity-0"
            {...props}
          >
            {placeholder && <option value="">{placeholder}</option>}
            {options.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>

          <Dropdown
            id={selectId}
            ariaLabelledBy={labelId}
            ariaLabel={!label ? props['aria-label'] : undefined}
            value={currentValue}
            onChange={handleDropdownChange}
            onBlur={handleDropdownBlur}
            options={dropdownOptions}
            placeholder={placeholder ?? 'Select...'}
            disabled={disabled}
            error={Boolean(error)}
            searchable={effectiveSearchable}
            searchPlaceholder={searchPlaceholder}
            preferredPlacement={preferredPlacement}
            triggerClassName={className}
          />
        </div>
        {error && <p className="field-error">{error}</p>}
      </div>
    );
  },
);

Select.displayName = 'Select';
