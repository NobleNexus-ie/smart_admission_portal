import { Leaf, Moon, Pause, Sun, Sunset } from 'lucide-react';
import { cn } from '@/lib/utils';
import { useNatureTheme, type NatureVibe } from './NatureThemeContext';

interface NatureMotionToggleProps {
  compact?: boolean;
  className?: string;
}

const VIBE_META: Record<
  NatureVibe,
  {
    label: string;
    compactLabel: string;
    nextLabel: string;
    buttonClass: string;
    iconClass: string;
  }
> = {
  morning: {
    label: 'Morning',
    compactLabel: 'Morning',
    nextLabel: 'Golden Hour',
    buttonClass:
      'border-amber-200/80 bg-amber-50/90 text-amber-900 hover:bg-amber-100',
    iconClass: 'text-amber-500',
  },
  golden: {
    label: 'Golden Hour',
    compactLabel: 'Golden',
    nextLabel: 'Firefly Night',
    buttonClass:
      'border-orange-200/80 bg-orange-50/90 text-orange-900 hover:bg-orange-100',
    iconClass: 'text-orange-500',
  },
  night: {
    label: 'Firefly Night',
    compactLabel: 'Firefly',
    nextLabel: 'Morning',
    buttonClass:
      'border-indigo-200/80 bg-indigo-50/90 text-indigo-900 hover:bg-indigo-100',
    iconClass: 'text-indigo-500',
  },
};

export function NatureMotionToggle({
  compact = false,
  className,
}: NatureMotionToggleProps) {
  const { reducedMotion, effectiveAnimationsEnabled, toggleAmbient, vibe, cycleVibe } =
    useNatureTheme();

  const meta = VIBE_META[vibe];

  const renderVibeIcon = () => {
    if (vibe === 'golden') {
      return <Sunset className={cn('h-3 w-3 shrink-0', meta.iconClass)} />;
    }
    if (vibe === 'night') {
      return <Moon className={cn('h-3 w-3 shrink-0', meta.iconClass)} />;
    }
    return <Sun className={cn('h-3 w-3 shrink-0', meta.iconClass)} />;
  };

  return (
    <div className={cn('inline-flex items-center gap-1', className)}>
      <button
        type="button"
        onMouseDown={(e) => e.preventDefault()}
        onClick={cycleVibe}
        aria-label={`Meadow vibe: ${meta.label}. Switch to ${meta.nextLabel}`}
        title={`Meadow vibe: ${meta.label} — switch to ${meta.nextLabel}`}
        className={cn(
          'inline-flex min-h-[44px] min-w-[44px] items-center justify-center gap-1.5 rounded-full border px-2.5 py-1.5 text-[11px] font-medium shadow-sm transition focus:outline-none focus:ring-2 focus:ring-emerald-400/40 sm:px-3',
          meta.buttonClass,
        )}
      >
        {renderVibeIcon()}
        <span className={compact ? 'hidden sm:inline' : undefined}>
          {compact ? meta.compactLabel : meta.label}
        </span>
      </button>

      {reducedMotion ? (
        <button
          type="button"
          disabled
          aria-pressed={false}
          aria-label="Ambient animations are paused because your device prefers reduced motion"
          title="Ambient animations are paused because your device prefers reduced motion"
          className="inline-flex min-h-[44px] min-w-[44px] items-center justify-center gap-1.5 rounded-full border border-slate-200 bg-slate-100/90 px-2.5 py-1.5 text-[11px] font-medium text-slate-500 opacity-80 sm:px-3"
        >
          <Pause className="h-3.5 w-3.5 shrink-0" />
          <span className={compact ? 'hidden sm:inline' : undefined}>
            {compact ? 'Motion off' : 'Motion off (OS)'}
          </span>
        </button>
      ) : (
        <button
          type="button"
          onMouseDown={(e) => e.preventDefault()}
          onClick={toggleAmbient}
          aria-pressed={effectiveAnimationsEnabled}
          aria-label={
            effectiveAnimationsEnabled
              ? 'Pause ambient nature animations'
              : 'Enable ambient nature animations'
          }
          title={
            effectiveAnimationsEnabled
              ? 'Pause ambient nature animations'
              : 'Enable ambient nature animations'
          }
          className={cn(
            'inline-flex min-h-[44px] min-w-[44px] items-center justify-center gap-1.5 rounded-full border px-2.5 py-1.5 text-[11px] font-medium shadow-sm transition focus:outline-none focus:ring-2 focus:ring-emerald-400/40 sm:px-3',
            effectiveAnimationsEnabled
              ? 'border-emerald-200 bg-emerald-50/90 text-emerald-800 hover:bg-emerald-100'
              : 'border-slate-200 bg-white/90 text-slate-700 hover:bg-slate-100',
          )}
        >
          {effectiveAnimationsEnabled ? (
            <Leaf className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
          ) : (
            <Pause className="h-3.5 w-3.5 shrink-0 text-slate-500" />
          )}
          <span className={compact ? 'hidden sm:inline' : undefined}>
            {effectiveAnimationsEnabled
              ? compact
                ? 'Nature'
                : 'Nature on'
              : 'Paused'}
          </span>
        </button>
      )}
    </div>
  );
}
