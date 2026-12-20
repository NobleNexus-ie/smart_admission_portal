import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { useNatureTheme } from './NatureThemeContext';

interface EnrollmentMascotProps {
  size?: 'sm' | 'md';
  isSending?: boolean;
  messageCount?: number;
  completeness?: number;
  isSubmitted?: boolean;
}

type ReactionMode = 'idle' | 'flutter' | 'milestone';

const SPARKLES = [
  { top: '-6px', left: '-4px', color: '#FBBF24', x: '-8px', y: '-12px', delay: '0ms' },
  { top: '-8px', right: '-4px', color: '#34D399', x: '8px', y: '-13px', delay: '90ms' },
  { bottom: '2px', right: '-7px', color: '#F472B6', x: '10px', y: '-8px', delay: '160ms' },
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
  const prevMilestoneRef = useRef(Math.floor(completeness / 25));
  const prevSubmittedRef = useRef(isSubmitted);
  const timerRef = useRef<number | null>(null);

  const triggerReaction = (mode: 'flutter' | 'milestone', durationMs: number) => {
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
    const nextMilestone = Math.floor(completeness / 25);
    const hitMilestone =
      (nextMilestone > prevMilestoneRef.current && nextMilestone >= 1) ||
      (isSubmitted && !prevSubmittedRef.current);
    const sentMessage =
      (isSending && !prevSendingRef.current) ||
      messageCount > prevMessageCountRef.current;

    if (hitMilestone) {
      triggerReaction('milestone', 1000);
    } else if (sentMessage) {
      triggerReaction('flutter', 700);
    }

    prevSendingRef.current = isSending;
    prevMessageCountRef.current = messageCount;
    prevMilestoneRef.current = nextMilestone;
    prevSubmittedRef.current = isSubmitted;
  }, [isSending, messageCount, completeness, isSubmitted, effectiveAnimationsEnabled]);

  useEffect(() => {
    if (!effectiveAnimationsEnabled) {
      setReaction('idle');
    }
  }, [effectiveAnimationsEnabled]);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const dimensions = size === 'md' ? 'h-10 w-10' : 'h-9 w-9';
  const iconSize = size === 'md' ? 'h-7 w-7' : 'h-6 w-6';
  const isReacting = effectiveAnimationsEnabled && reaction !== 'idle';
  const isMilestone = effectiveAnimationsEnabled && reaction === 'milestone';

  return (
    <div
      className={`nature-animated relative flex shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand-500 via-sky-500 to-emerald-400 shadow-glow${
        effectiveAnimationsEnabled ? '' : ' nature-paused'
      } ${dimensions}`}
      aria-hidden="true"
    >
      {isMilestone && (
        <div
          key={`sparkle-${reactionKey}`}
          className="pointer-events-none absolute inset-0"
        >
          {SPARKLES.map((sp, idx) => (
            <svg
              key={idx}
              className="nature-sparkle absolute h-3 w-3"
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

      <div
        key={isReacting ? `mascot-${reactionKey}` : 'mascot-idle'}
        className={`pointer-events-none flex items-center justify-center ${
          isMilestone
            ? 'nature-mascot-hop'
            : effectiveAnimationsEnabled
              ? 'nature-mascot-idle'
              : ''
        }`}
      >
        <svg
          className={`${iconSize} pointer-events-none`}
          viewBox="0 0 40 40"
          fill="none"
        >
          {/* Little mint leaf sprout on head */}
          <path
            d="M20 10C19.5 6.5 22 4 25.5 4.2C25 7.4 22.8 9.6 20 10Z"
            fill="#86EFAC"
          />
          <path
            d="M20 10C18.5 7 15.8 5.5 13 6C14 8.5 17 10 20 10Z"
            fill="#BBF7D0"
          />
          <path d="M20 10V13" stroke="#34D399" strokeWidth="1.6" strokeLinecap="round" />

          {/* Left fluttering wing */}
          <ellipse
            cx="10.5"
            cy="24.5"
            rx="5.5"
            ry="3.6"
            transform="rotate(-18 10.5 24.5)"
            fill="#BAE6FD"
            className={`nature-wing-left${isReacting ? ' nature-wing-left-active' : ''}`}
          />
          {/* Right fluttering wing */}
          <ellipse
            cx="29.5"
            cy="24.5"
            rx="5.5"
            ry="3.6"
            transform="rotate(18 29.5 24.5)"
            fill="#BAE6FD"
            className={`nature-wing-right${isReacting ? ' nature-wing-right-active' : ''}`}
          />

          {/* Round friendly songbird body */}
          <circle cx="20" cy="23.5" r="11" fill="#FFFFFF" />
          {/* Soft cream belly */}
          <ellipse cx="20" cy="27.5" rx="6.8" ry="5" fill="#FEF9C3" fillOpacity="0.9" />

          {/* Bright eyes */}
          <circle cx="15.8" cy="21" r="2.1" fill="#1E293B" />
          <circle cx="16.4" cy="20.3" r="0.7" fill="#FFFFFF" />
          <circle cx="24.2" cy="21" r="2.1" fill="#1E293B" />
          <circle cx="24.8" cy="20.3" r="0.7" fill="#FFFFFF" />

          {/* Rosy cheeks */}
          <circle cx="12.8" cy="24.2" r="1.6" fill="#FBCFE8" fillOpacity="0.9" />
          <circle cx="27.2" cy="24.2" r="1.6" fill="#FBCFE8" fillOpacity="0.9" />

          {/* Golden beak */}
          <path d="M17.8 23.2L20 26.8L22.2 23.2H17.8Z" fill="#FBBF24" />
        </svg>
      </div>
    </div>
  );
}
