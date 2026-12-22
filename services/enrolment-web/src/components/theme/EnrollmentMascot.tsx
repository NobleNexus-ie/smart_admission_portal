import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { useNatureTheme } from './NatureThemeContext';

interface EnrollmentMascotProps {
  size?: 'sm' | 'md';
  isSending?: boolean;
  messageCount?: number;
  completeness?: number;
  isSubmitted?: boolean;
}

type ReactionMode = 'idle' | 'flutter' | 'milestone' | 'spin';

const SENDING_SPARKLES = [
  { top: '-6px', left: '-5px', color: '#FDE047', x: '-9px', y: '-14px', delay: '0ms' },
  { top: '-8px', right: '-4px', color: '#38BDF8', x: '9px', y: '-15px', delay: '180ms' },
  { bottom: '0px', left: '-7px', color: '#F9A8D4', x: '-11px', y: '-11px', delay: '360ms' },
  { bottom: '2px', right: '-7px', color: '#6EE7B7', x: '11px', y: '-12px', delay: '540ms' },
] as const;

const CONFETTI_BURST = [
  { top: '-6px', left: '2px', color: '#F472B6', x: '-16px', up: '-20px', end: '14px', dur: '1.15s', delay: '0ms', kind: 'petal' },
  { top: '-8px', left: '16px', color: '#FBBF24', x: '4px', up: '-24px', end: '10px', dur: '1.2s', delay: '60ms', kind: 'sparkle' },
  { top: '-5px', right: '2px', color: '#34D399', x: '16px', up: '-18px', end: '16px', dur: '1.12s', delay: '90ms', kind: 'petal' },
  { top: '4px', left: '-5px', color: '#38BDF8', x: '-20px', up: '-12px', end: '18px', dur: '1.18s', delay: '130ms', kind: 'petal' },
  { top: '4px', right: '-5px', color: '#A78BFA', x: '19px', up: '-14px', end: '18px', dur: '1.22s', delay: '40ms', kind: 'sparkle' },
  { top: '-4px', left: '10px', color: '#FB923C', x: '-8px', up: '-22px', end: '12px', dur: '1.1s', delay: '110ms', kind: 'petal' },
] as const;

const CLICK_BURST = [
  { top: '-6px', left: '-3px', color: '#F472B6', x: '-12px', y: '-15px', delay: '0ms', kind: 'heart' },
  { top: '-8px', right: '-3px', color: '#FBBF24', x: '12px', y: '-16px', delay: '70ms', kind: 'sparkle' },
  { bottom: '2px', right: '-7px', color: '#34D399', x: '14px', y: '-10px', delay: '130ms', kind: 'petal' },
  { bottom: '2px', left: '-7px', color: '#38BDF8', x: '-13px', y: '-11px', delay: '100ms', kind: 'sparkle' },
] as const;

export function EnrollmentMascot({
  size = 'sm',
  isSending = false,
  messageCount = 0,
  completeness = 0,
  isSubmitted = false,
}: EnrollmentMascotProps) {
  const { effectiveAnimationsEnabled } = useNatureTheme();
  const [reaction, setReaction] = useState<ReactionMode>('idle');
  const [reactionKey, setReactionKey] = useState(0);

  const prevSendingRef = useRef(isSending);
  const prevMessageCountRef = useRef(messageCount);
  const prevMilestoneRef = useRef(Math.min(4, Math.floor(completeness / 25)));
  const prevSubmittedRef = useRef(isSubmitted);
  const timerRef = useRef<number | null>(null);

  const triggerReaction = (
    mode: Exclude<ReactionMode, 'idle'>,
    durationMs: number,
  ) => {
    if (!effectiveAnimationsEnabled) return;
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    setReaction(mode);
    setReactionKey((k) => k + 1);
    timerRef.current = window.setTimeout(() => {
      setReaction('idle');
      timerRef.current = null;
    }, durationMs);
  };

  useEffect(() => {
    const nextMilestone = Math.min(4, Math.floor(completeness / 25));
    const hitMilestone =
      (nextMilestone > prevMilestoneRef.current && nextMilestone >= 1) ||
      (isSubmitted && !prevSubmittedRef.current);
    const sentMessage =
      (isSending && !prevSendingRef.current) ||
      messageCount > prevMessageCountRef.current;

    if (hitMilestone) {
      triggerReaction('milestone', 1200);
    } else if (sentMessage) {
      triggerReaction('flutter', 720);
    }

    prevSendingRef.current = isSending;
    prevMessageCountRef.current = messageCount;
    prevMilestoneRef.current = nextMilestone;
    prevSubmittedRef.current = isSubmitted;
  }, [isSending, messageCount, completeness, isSubmitted, effectiveAnimationsEnabled]);

  useEffect(() => {
    if (!effectiveAnimationsEnabled) {
      setReaction('idle');
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    }
  }, [effectiveAnimationsEnabled]);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const handleClick = () => {
    triggerReaction('spin', 950);
  };

  const dimensions = size === 'md' ? 'h-10 w-10' : 'h-9 w-9';
  const iconSize = size === 'md' ? 'h-7 w-7' : 'h-6 w-6';
  const isReacting = effectiveAnimationsEnabled && reaction !== 'idle';
  const isMilestone = effectiveAnimationsEnabled && reaction === 'milestone';
  const isSpinning = effectiveAnimationsEnabled && reaction === 'spin';
  const isActivelySending = effectiveAnimationsEnabled && isSending && !isMilestone && !isSpinning;

  const wrapperAnimClass = isSpinning
    ? 'nature-mascot-spin-hop'
    : isMilestone
      ? 'nature-mascot-hop'
      : isActivelySending
        ? 'nature-mascot-sending'
        : effectiveAnimationsEnabled
          ? 'nature-mascot-idle'
          : '';

  const leftWingClass = isActivelySending || isSpinning
    ? 'nature-wing-left nature-wing-left-sending'
    : isReacting
      ? 'nature-wing-left nature-wing-left-active'
      : 'nature-wing-left';

  const rightWingClass = isActivelySending || isSpinning
    ? 'nature-wing-right nature-wing-right-sending'
    : isReacting
      ? 'nature-wing-right nature-wing-right-active'
      : 'nature-wing-right';

  return (
    <button
      type="button"
      tabIndex={-1}
      onMouseDown={(e) => e.preventDefault()}
      onClick={handleClick}
      aria-label="Playful enrollment bird mascot"
      title="Click to say hi!"
      className={`nature-animated relative flex shrink-0 cursor-pointer items-center justify-center overflow-visible rounded-xl bg-gradient-to-br from-brand-500 via-sky-500 to-emerald-400 shadow-glow transition-transform duration-150 hover:scale-105 active:scale-95 focus:outline-none${
        effectiveAnimationsEnabled ? '' : ' nature-paused'
      } ${dimensions}`}
    >
      {/* Continuous sparkle trail while isSending is true */}
      {isActivelySending && (
        <div className="pointer-events-none absolute inset-0" aria-hidden="true">
          {SENDING_SPARKLES.map((sp, idx) => (
            <svg
              key={idx}
              className="nature-sending-sparkle absolute h-2.5 w-2.5"
              style={
                {
                  top: 'top' in sp ? sp.top : undefined,
                  bottom: 'bottom' in sp ? sp.bottom : undefined,
                  left: 'left' in sp ? sp.left : undefined,
                  right: 'right' in sp ? sp.right : undefined,
                  animationDelay: sp.delay,
                  '--sp-x': sp.x,
                  '--sp-y': sp.y,
                } as CSSProperties
              }
              viewBox="0 0 12 12"
              fill="none"
            >
              <path
                d="M6 0.5L7.4 4.6L11.5 6L7.4 7.4L6 11.5L4.6 7.4L0.5 6L4.6 4.6L6 0.5Z"
                fill={sp.color}
              />
            </svg>
          ))}
        </div>
      )}

      {/* Floating confetti petals & sparkles on 25/50/75/100% milestones */}
      {isMilestone && (
        <div
          key={`confetti-${reactionKey}`}
          className="pointer-events-none absolute inset-0"
          aria-hidden="true"
        >
          {CONFETTI_BURST.map((cf, idx) => (
            <svg
              key={idx}
              className="nature-confetti absolute h-3 w-3"
              style={
                {
                  top: cf.top,
                  left: 'left' in cf ? cf.left : undefined,
                  right: 'right' in cf ? cf.right : undefined,
                  animationDelay: cf.delay,
                  '--cf-x': cf.x,
                  '--cf-up': cf.up,
                  '--cf-end': cf.end,
                  '--cf-duration': cf.dur,
                } as CSSProperties
              }
              viewBox="0 0 12 12"
              fill="none"
            >
              {cf.kind === 'sparkle' ? (
                <path
                  d="M6 0.5L7.4 4.6L11.5 6L7.4 7.4L6 11.5L4.6 7.4L0.5 6L4.6 4.6L6 0.5Z"
                  fill={cf.color}
                />
              ) : (
                <path
                  d="M6 1C9 3.5 9 8.5 6 11C3 8.5 3 3.5 6 1Z"
                  fill={cf.color}
                />
              )}
            </svg>
          ))}
        </div>
      )}

      {/* Friendly sparkle/heart/petal pop on click */}
      {isSpinning && (
        <div
          key={`click-${reactionKey}`}
          className="pointer-events-none absolute inset-0"
          aria-hidden="true"
        >
          {CLICK_BURST.map((item, idx) => (
            <svg
              key={idx}
              className="nature-sparkle absolute h-3 w-3"
              style={
                {
                  top: 'top' in item ? item.top : undefined,
                  bottom: 'bottom' in item ? item.bottom : undefined,
                  left: 'left' in item ? item.left : undefined,
                  right: 'right' in item ? item.right : undefined,
                  animationDelay: item.delay,
                  '--sp-x': item.x,
                  '--sp-y': item.y,
                } as CSSProperties
              }
              viewBox="0 0 12 12"
              fill="none"
            >
              {item.kind === 'heart' ? (
                <path
                  d="M6 10.5C6 10.5 1.5 7.4 1.5 4.3C1.5 2.8 2.6 1.7 4 1.7C4.9 1.7 5.6 2.2 6 2.9C6.4 2.2 7.1 1.7 8 1.7C9.4 1.7 10.5 2.8 10.5 4.3C10.5 7.4 6 10.5 6 10.5Z"
                  fill={item.color}
                />
              ) : item.kind === 'petal' ? (
                <path d="M6 1C9 3.5 9 8.5 6 11C3 8.5 3 3.5 6 1Z" fill={item.color} />
              ) : (
                <path
                  d="M6 0.5L7.4 4.6L11.5 6L7.4 7.4L6 11.5L4.6 7.4L0.5 6L4.6 4.6L6 0.5Z"
                  fill={item.color}
                />
              )}
            </svg>
          ))}
        </div>
      )}

      {/* Celebratory ambient confetti sparkles when submitted */}
      {isSubmitted && effectiveAnimationsEnabled && !isMilestone && !isSpinning && (
        <div className="pointer-events-none absolute inset-0" aria-hidden="true">
          <svg
            className="nature-sending-sparkle absolute -left-1.5 -top-1.5 h-2.5 w-2.5"
            style={{ animationDelay: '0ms', '--sp-x': '-8px', '--sp-y': '-12px' } as CSSProperties}
            viewBox="0 0 12 12"
            fill="none"
          >
            <path d="M6 0.5L7.4 4.6L11.5 6L7.4 7.4L6 11.5L4.6 7.4L0.5 6L4.6 4.6L6 0.5Z" fill="#FDE047" />
          </svg>
          <svg
            className="nature-sending-sparkle absolute -right-1.5 -top-2 h-2.5 w-2.5"
            style={{ animationDelay: '420ms', '--sp-x': '9px', '--sp-y': '-13px' } as CSSProperties}
            viewBox="0 0 12 12"
            fill="none"
          >
            <path d="M6 1C9 3.5 9 8.5 6 11C3 8.5 3 3.5 6 1Z" fill="#F472B6" />
          </svg>
        </div>
      )}

      <div
        key={isReacting ? `mascot-${reactionKey}` : isActivelySending ? 'mascot-sending' : 'mascot-idle'}
        className={`pointer-events-none relative flex items-center justify-center ${wrapperAnimClass}`}
      >
        <svg
          className={`${iconSize} pointer-events-none overflow-visible`}
          viewBox="0 0 40 40"
          fill="none"
        >
          {/* Celebratory golden crown when submitted, otherwise mint leaf sprout */}
          {isSubmitted ? (
            <g className="nature-crown-bob">
              <path
                d="M12.5 13L11.5 5.8L16.5 9.6L20 4.5L23.5 9.6L28.5 5.8L27.5 13Z"
                fill="#FBBF24"
                stroke="#F59E0B"
                strokeWidth="1.2"
                strokeLinejoin="round"
              />
              <circle cx="11.5" cy="5.5" r="1.2" fill="#F472B6" />
              <circle cx="20" cy="4.2" r="1.4" fill="#38BDF8" />
              <circle cx="28.5" cy="5.5" r="1.2" fill="#34D399" />
            </g>
          ) : (
            <>
              <path
                d="M20 10C19.5 6.5 22 4 25.5 4.2C25 7.4 22.8 9.6 20 10Z"
                fill="#86EFAC"
              />
              <path
                d="M20 10C18.5 7 15.8 5.5 13 6C14 8.5 17 10 20 10Z"
                fill="#BBF7D0"
              />
              <path d="M20 10V13" stroke="#34D399" strokeWidth="1.6" strokeLinecap="round" />
            </>
          )}

          {/* Left fluttering wing */}
          <ellipse
            cx="10.5"
            cy="24.5"
            rx="5.5"
            ry="3.6"
            transform="rotate(-18 10.5 24.5)"
            fill="#BAE6FD"
            className={leftWingClass}
          />
          {/* Right fluttering wing */}
          <ellipse
            cx="29.5"
            cy="24.5"
            rx="5.5"
            ry="3.6"
            transform="rotate(18 29.5 24.5)"
            fill="#BAE6FD"
            className={rightWingClass}
          />

          {/* Round friendly songbird body */}
          <circle cx="20" cy="23.5" r="11" fill="#FFFFFF" />
          {/* Soft cream belly */}
          <ellipse cx="20" cy="27.5" rx="6.8" ry="5" fill="#FEF9C3" fillOpacity="0.9" />

          {/* Bright blinking eyes */}
          <g className={effectiveAnimationsEnabled ? 'nature-mascot-blink' : ''}>
            <circle cx="15.8" cy="21" r="2.1" fill="#1E293B" />
            <circle cx="16.4" cy="20.3" r="0.7" fill="#FFFFFF" />
          </g>
          <g className={effectiveAnimationsEnabled ? 'nature-mascot-blink' : ''}>
            <circle cx="24.2" cy="21" r="2.1" fill="#1E293B" />
            <circle cx="24.8" cy="20.3" r="0.7" fill="#FFFFFF" />
          </g>

          {/* Rosy cheeks */}
          <circle cx="12.8" cy="24.2" r="1.6" fill="#FBCFE8" fillOpacity="0.9" />
          <circle cx="27.2" cy="24.2" r="1.6" fill="#FBCFE8" fillOpacity="0.9" />

          {/* Golden beak */}
          <path d="M17.8 23.2L20 26.8L22.2 23.2H17.8Z" fill="#FBBF24" />
        </svg>
      </div>
    </button>
  );
}
