import { Leaf, Pause } from 'lucide-react';
import { cn } from '@/lib/utils';
import { useNatureTheme } from './NatureThemeContext';

interface NatureMotionToggleProps {
  compact?: boolean;
  className?: string;
}

export function NatureMotionToggle({
  compact = false,
  className,
}: NatureMotionToggleProps) {
  const { reducedMotion, effectiveAnimationsEnabled, toggleAmbient } =
    useNatureTheme();

  if (reducedMotion) {
    return (
      <button
        type="button"
        disabled
        aria-pressed={false}
        title="Ambient animations are paused because your device prefers reduced motion"
        className={cn(
          'inline-flex items-center gap-1.5 rounded-full border border-slate-200 bg-slate-100/90 px-2.5 py-1 text-[11px] font-medium text-slate-500 opacity-80',
          className,
        )}
      >
        <Pause className="h-3 w-3 shrink-0" />
        <span>{compact ? 'Motion off' : 'Motion off (OS)'}</span>
      </button>
    );
  }

  return (
    <button
      type="button"
      onClick={toggleAmbient}
      aria-pressed={effectiveAnimationsEnabled}
      title={
        effectiveAnimationsEnabled
          ? 'Pause ambient nature animations'
          : 'Enable ambient nature animations'
      }
      className={cn(
        'inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium shadow-sm transition focus:outline-none focus:ring-2 focus:ring-emerald-400/40',
        effectiveAnimationsEnabled
          ? 'border-emerald-200 bg-emerald-50/90 text-emerald-800 hover:bg-emerald-100'
          : 'border-slate-200 bg-white/90 text-slate-700 hover:bg-slate-100',
        className,
      )}
    >
      {effectiveAnimationsEnabled ? (
        <Leaf className="h-3 w-3 shrink-0 text-emerald-600" />
      ) : (
        <Pause className="h-3 w-3 shrink-0 text-slate-500" />
      )}
      <span>
        {effectiveAnimationsEnabled
          ? compact
            ? 'Nature'
            : 'Nature on'
          : 'Paused'}
      </span>
    </button>
  );
}
