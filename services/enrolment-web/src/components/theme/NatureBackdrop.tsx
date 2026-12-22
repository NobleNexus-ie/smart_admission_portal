import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
} from 'react';
import { useLocation } from 'react-router-dom';
import { useNatureTheme, type NatureVibe } from './NatureThemeContext';

type CritterId =
  | 'bird'
  | 'left-tree'
  | 'left-bush'
  | 'bunny'
  | 'butterflies'
  | 'squirrel'
  | 'right-tree'
  | 'right-bush'
  | 'fox';

type BurstKind =
  | 'chirp'
  | 'leaf-shower'
  | 'heart-leaf'
  | 'acorn-leaf'
  | 'butterfly-puff'
  | 'margin-ripple';

interface ActiveBurst {
  id: number;
  kind: BurstKind;
  x: number;
  y: number;
  accent?: string;
}

interface SafeLayout {
  safeLeft: number;
  safeBottom: number;
  sideMargin: number;
  showMarginCritters: boolean;
}

interface RoamerState {
  x: number;
  y: number;
  vx: number;
  vy: number;
  baseSpeed: number;
  phaseX: number;
  phaseY: number;
  freqX: number;
  freqY: number;
  sideBias: 'left' | 'right' | 'meadow';
}

const DRIFTING_LEAVES = [
  { left: '8%', size: 15, color: '#86EFAC', duration: '17s', delay: '-2s' },
  { left: '21%', size: 13, color: '#F9A8D4', duration: '21s', delay: '-11s' },
  { left: '42%', size: 11, color: '#FDE68A', duration: '19s', delay: '-6s' },
  { left: '66%', size: 14, color: '#A7F3D0', duration: '22s', delay: '-15s' },
  { left: '82%', size: 13, color: '#FBCFE8', duration: '18s', delay: '-4s' },
  { left: '93%', size: 15, color: '#BEF264', duration: '20s', delay: '-13s' },
] as const;

const CLOUDS = [
  { top: '6%', width: 150, duration: '62s', delay: '-14s', opacity: 0.72 },
  { top: '13%', width: 118, duration: '78s', delay: '-44s', opacity: 0.58 },
  { top: '22%', width: 132, duration: '68s', delay: '-29s', opacity: 0.48 },
] as const;

const GLIDING_BIRDS = [
  { top: '10%', scale: 0.95, duration: '26s', delay: '-5s', color: '#6366F1' },
  { top: '17%', scale: 0.72, duration: '32s', delay: '-19s', color: '#0EA5E9' },
  { top: '26%', scale: 0.8, duration: '29s', delay: '-12s', color: '#10B981' },
] as const;

const NIGHT_STARS = [
  { left: '12%', top: '8%', size: 9, duration: '3.1s', delay: '0s' },
  { left: '24%', top: '14%', size: 6, duration: '2.6s', delay: '-1.1s' },
  { left: '34%', top: '7%', size: 7, duration: '3.8s', delay: '-2.2s' },
  { left: '48%', top: '11%', size: 5, duration: '2.9s', delay: '-0.6s' },
  { left: '61%', top: '6%', size: 8, duration: '3.5s', delay: '-1.8s' },
  { left: '72%', top: '15%', size: 6, duration: '2.7s', delay: '-0.4s' },
  { left: '79%', top: '9%', size: 9, duration: '3.3s', delay: '-2.5s' },
  { left: '18%', top: '24%', size: 5, duration: '3.6s', delay: '-1.4s' },
  { left: '86%', top: '26%', size: 7, duration: '2.8s', delay: '-0.9s' },
  { left: '94%', top: '19%', size: 6, duration: '3.4s', delay: '-1.9s' },
] as const;

const ROAMING_BUTTERFLIES = [
  { colorA: '#F9A8D4', colorB: '#FBCFE8', flap: '0.24s', delay: '0s', scale: 1 },
  { colorA: '#93C5FD', colorB: '#BAE6FD', flap: '0.28s', delay: '-0.08s', scale: 0.86 },
  { colorA: '#FDE68A', colorB: '#FEF3C7', flap: '0.22s', delay: '-0.12s', scale: 0.92 },
  { colorA: '#C4B5FD', colorB: '#DDD6FE', flap: '0.26s', delay: '-0.05s', scale: 0.82 },
] as const;

const ROAMING_FIREFLIES = [
  { size: 7, duration: '2.6s', delay: '0s' },
  { size: 6, duration: '3.2s', delay: '-1.1s' },
  { size: 8, duration: '2.9s', delay: '-0.5s' },
  { size: 5, duration: '3.5s', delay: '-2.1s' },
  { size: 7, duration: '2.4s', delay: '-1.4s' },
  { size: 6, duration: '3.1s', delay: '-0.8s' },
  { size: 8, duration: '2.8s', delay: '-2.4s' },
  { size: 5, duration: '3.4s', delay: '-1.7s' },
  { size: 7, duration: '2.7s', delay: '-0.3s' },
  { size: 6, duration: '3.3s', delay: '-1.9s' },
] as const;

const VIBE_BURST_PALETTES: Record<NatureVibe, readonly string[]> = {
  morning: ['#F472B6', '#34D399', '#FBBF24', '#38BDF8', '#A78BFA', '#FB923C'],
  golden: ['#F59E0B', '#FB923C', '#FB7185', '#FDE68A', '#84CC16', '#FDBA74'],
  night: ['#FDE047', '#C4B5FD', '#5EEAD4', '#BAE6FD', '#F9A8D4', '#FBBF24'],
};

const LEAF_SHOWER_ITEMS = [
  { x: -34, y: 88, rot: -170, dur: '1.35s', delay: '0ms', color: '#86EFAC', kind: 'leaf' },
  { x: -16, y: 108, rot: 145, dur: '1.45s', delay: '45ms', color: '#F9A8D4', kind: 'petal' },
  { x: 4, y: 122, rot: -130, dur: '1.5s', delay: '90ms', color: '#B45309', kind: 'acorn' },
  { x: 24, y: 98, rot: 190, dur: '1.3s', delay: '25ms', color: '#34D399', kind: 'leaf' },
  { x: 38, y: 112, rot: 160, dur: '1.42s', delay: '70ms', color: '#FDE68A', kind: 'petal' },
  { x: -26, y: 118, rot: -210, dur: '1.48s', delay: '110ms', color: '#FBCFE8', kind: 'petal' },
  { x: 14, y: 84, rot: 120, dur: '1.28s', delay: '60ms', color: '#BEF264', kind: 'leaf' },
  { x: -6, y: 102, rot: -145, dur: '1.38s', delay: '130ms', color: '#FB923C', kind: 'petal' },
] as const;

const HIT_ORDER: readonly CritterId[] = [
  'bunny',
  'fox',
  'squirrel',
  'bird',
  'butterflies',
  'left-bush',
  'right-bush',
  'left-tree',
  'right-tree',
];

const REACTION_DURATION_MS: Record<CritterId, number> = {
  bird: 1100,
  'left-tree': 760,
  'right-tree': 760,
  'left-bush': 760,
  'right-bush': 760,
  bunny: 860,
  fox: 950,
  squirrel: 900,
  butterflies: 1100,
};

const BURST_DURATION_MS: Record<BurstKind, number> = {
  chirp: 1350,
  'leaf-shower': 1700,
  'heart-leaf': 1250,
  'acorn-leaf': 1250,
  'butterfly-puff': 1200,
  'margin-ripple': 1050,
};

const MAX_BURSTS = 10;

const BLOCKED_SELECTOR =
  'button, a, input, textarea, select, option, label, summary, details, [role="button"], [role="link"], [role="checkbox"], [role="radio"], [role="tab"], [role="menuitem"], [role="combobox"], [role="listbox"], [role="dialog"], [contenteditable="true"], [data-nature-quiet="true"], aside, nav, header, footer, form, table, .interactive-card, .glass-card, .stat-card, .max-w-3xl, .max-w-4xl, .max-w-5xl, .max-w-6xl, .max-w-2xl, .max-w-xl, .max-w-lg, .max-w-md, .page-container';

function createRoamers(
  count: number,
  width: number,
  height: number,
  safeLeft: number,
  mode: 'butterfly' | 'firefly',
): RoamerState[] {
  const usableWidth = Math.max(width - safeLeft, 240);
  const items: RoamerState[] = [];
  for (let i = 0; i < count; i += 1) {
    const sideBias: RoamerState['sideBias'] =
      i % 3 === 0 ? 'left' : i % 3 === 1 ? 'right' : 'meadow';
    const baseX =
      sideBias === 'left'
        ? safeLeft + 40 + (usableWidth * 0.22 * ((i * 37) % 10)) / 10
        : sideBias === 'right'
          ? width - 40 - (usableWidth * 0.22 * ((i * 53) % 10)) / 10
          : safeLeft + usableWidth * (0.2 + ((i * 29) % 60) / 100);
    const minY = mode === 'butterfly' ? height * 0.42 : height * 0.28;
    const maxY = height * 0.9;
    const baseY = minY + ((maxY - minY) * ((i * 41) % 100)) / 100;
    items.push({
      x: baseX,
      y: baseY,
      vx: (i % 2 === 0 ? 1 : -1) * (mode === 'butterfly' ? 0.45 : 0.28),
      vy: (i % 3 === 0 ? -1 : 1) * 0.18,
      baseSpeed: mode === 'butterfly' ? 0.55 + (i % 3) * 0.12 : 0.34 + (i % 4) * 0.06,
      phaseX: i * 1.7 + 0.3,
      phaseY: i * 2.3 + 1.1,
      freqX: 0.00055 + (i % 4) * 0.00014,
      freqY: 0.0008 + (i % 3) * 0.00022,
      sideBias,
    });
  }
  return items;
}

function renderBurst(burst: ActiveBurst, vibe: NatureVibe) {
  const palette = VIBE_BURST_PALETTES[vibe];

  if (burst.kind === 'chirp') {
    const items = [
      { x: -16, y: -38, delay: '0ms', color: '#0EA5E9', glyph: '♪' },
      { x: 14, y: -46, delay: '80ms', color: '#FBBF24', glyph: '♫' },
      { x: 24, y: -26, delay: '140ms', color: '#F472B6', glyph: '✦' },
      { x: -24, y: -22, delay: '110ms', color: '#34D399', glyph: '✦' },
    ];
    return (
      <div
        key={burst.id}
        className="pointer-events-none fixed z-0"
        style={{ left: `${burst.x}px`, top: `${burst.y}px` }}
      >
        {items.map((item, idx) => (
          <svg
            key={idx}
            className="nature-chirp-note absolute -left-3 -top-3 h-6 w-6"
            style={
              {
                animationDelay: item.delay,
                '--burst-x': `${item.x}px`,
                '--burst-y': `${item.y}px`,
              } as CSSProperties
            }
            viewBox="0 0 24 24"
            fill="none"
          >
            {item.glyph === '✦' ? (
              <path
                d="M12 2C12.8 7.5 16.5 11.2 22 12C16.5 12.8 12.8 16.5 12 22C11.2 16.5 7.5 12.8 2 12C7.5 11.2 11.2 7.5 12 2Z"
                fill={item.color}
              />
            ) : (
              <text
                x="12"
                y="17"
                textAnchor="middle"
                fontSize="16"
                fontWeight="700"
                fill={item.color}
              >
                {item.glyph}
              </text>
            )}
          </svg>
        ))}
      </div>
    );
  }

  if (burst.kind === 'leaf-shower') {
    return (
      <div
        key={burst.id}
        className="pointer-events-none fixed z-0"
        style={{ left: `${burst.x}px`, top: `${burst.y}px` }}
      >
        {LEAF_SHOWER_ITEMS.map((item, idx) => (
          <svg
            key={idx}
            className="nature-leaf-shower absolute -left-2 -top-2 h-4 w-4"
            style={
              {
                animationDelay: item.delay,
                '--drop-x': `${item.x}px`,
                '--drop-y': `${item.y}px`,
                '--drop-rot': `${item.rot}deg`,
                '--drop-duration': item.dur,
              } as CSSProperties
            }
            viewBox="0 0 20 20"
            fill="none"
          >
            {item.kind === 'acorn' ? (
              <g>
                <ellipse cx="10" cy="12" rx="4.5" ry="5.5" fill="#D97706" />
                <path d="M4.5 9C4.5 6 7 4.5 10 4.5C13 4.5 15.5 6 15.5 9Z" fill="#78350F" />
                <path d="M10 4.5V2.2" stroke="#78350F" strokeWidth="1.6" strokeLinecap="round" />
              </g>
            ) : item.kind === 'petal' ? (
              <path
                d="M10 2C14.5 6 14.5 13 10 18C5.5 13 5.5 6 10 2Z"
                fill={item.color}
              />
            ) : (
              <g>
                <path
                  d="M3 17C3 9 9 3 17 3C17 11 11 17 3 17Z"
                  fill={item.color}
                />
                <path
                  d="M5 15L14.5 5.5"
                  stroke="#FFFFFF"
                  strokeOpacity="0.65"
                  strokeWidth="1.2"
                  strokeLinecap="round"
                />
              </g>
            )}
          </svg>
        ))}
      </div>
    );
  }

  if (burst.kind === 'heart-leaf') {
    const heartColor = burst.accent || '#F472B6';
    const items = [
      { x: -12, y: -34, delay: '0ms', kind: 'heart', color: heartColor },
      { x: 14, y: -28, delay: '85ms', kind: 'leaf', color: '#34D399' },
      { x: 0, y: -44, delay: '130ms', kind: 'sparkle', color: '#FBBF24' },
    ];
    return (
      <div
        key={burst.id}
        className="pointer-events-none fixed z-0"
        style={{ left: `${burst.x}px`, top: `${burst.y}px` }}
      >
        {items.map((item, idx) => (
          <svg
            key={idx}
            className="nature-heart-pop absolute -left-2.5 -top-2.5 h-5 w-5"
            style={
              {
                animationDelay: item.delay,
                '--burst-x': `${item.x}px`,
                '--burst-y': `${item.y}px`,
              } as CSSProperties
            }
            viewBox="0 0 20 20"
            fill="none"
          >
            {item.kind === 'heart' ? (
              <path
                d="M10 17C10 17 3 12.2 3 7.2C3 4.8 4.8 3 7 3C8.4 3 9.5 3.8 10 4.8C10.5 3.8 11.6 3 13 3C15.2 3 17 4.8 17 7.2C17 12.2 10 17 10 17Z"
                fill={item.color}
              />
            ) : item.kind === 'leaf' ? (
              <path
                d="M4 16C4 9 9 4 16 4C16 11 11 16 4 16Z"
                fill={item.color}
              />
            ) : (
              <path
                d="M10 2C10.7 6.5 13.5 9.3 18 10C13.5 10.7 10.7 13.5 10 18C9.3 13.5 6.5 10.7 2 10C6.5 9.3 9.3 6.5 10 2Z"
                fill={item.color}
              />
            )}
          </svg>
        ))}
      </div>
    );
  }

  if (burst.kind === 'acorn-leaf') {
    const items = [
      { x: -14, y: -32, delay: '0ms', kind: 'acorn' },
      { x: 14, y: -30, delay: '70ms', kind: 'leaf', color: '#F59E0B' },
      { x: 2, y: -42, delay: '120ms', kind: 'leaf', color: '#34D399' },
    ];
    return (
      <div
        key={burst.id}
        className="pointer-events-none fixed z-0"
        style={{ left: `${burst.x}px`, top: `${burst.y}px` }}
      >
        {items.map((item, idx) => (
          <svg
            key={idx}
            className="nature-heart-pop absolute -left-2.5 -top-2.5 h-5 w-5"
            style={
              {
                animationDelay: item.delay,
                '--burst-x': `${item.x}px`,
                '--burst-y': `${item.y}px`,
              } as CSSProperties
            }
            viewBox="0 0 20 20"
            fill="none"
          >
            {item.kind === 'acorn' ? (
              <g>
                <ellipse cx="10" cy="12" rx="4.5" ry="5.5" fill="#D97706" />
                <path d="M4.5 9C4.5 6 7 4.5 10 4.5C13 4.5 15.5 6 15.5 9Z" fill="#78350F" />
                <path d="M10 4.5V2.2" stroke="#78350F" strokeWidth="1.6" strokeLinecap="round" />
              </g>
            ) : (
              <path
                d="M4 16C4 9 9 4 16 4C16 11 11 16 4 16Z"
                fill={item.color}
              />
            )}
          </svg>
        ))}
      </div>
    );
  }

  if (burst.kind === 'butterfly-puff') {
    const angles = [0, 60, 120, 180, 240, 300];
    return (
      <div
        key={burst.id}
        className="pointer-events-none fixed z-0"
        style={{ left: `${burst.x}px`, top: `${burst.y}px` }}
      >
        {angles.map((deg, idx) => {
          const rad = (deg * Math.PI) / 180;
          const dist = 26 + (idx % 2) * 10;
          return (
            <svg
              key={idx}
              className="nature-margin-petal absolute h-3.5 w-3.5"
              style={
                {
                  animationDelay: `${idx * 25}ms`,
                  '--burst-x': `${Math.cos(rad) * dist}px`,
                  '--burst-y': `${Math.sin(rad) * dist - 10}px`,
                  '--drop-rot': `${idx % 2 === 0 ? 120 : -120}deg`,
                } as CSSProperties
              }
              viewBox="0 0 16 16"
              fill="none"
            >
              <path
                d="M8 1C8.6 5 11 7.4 15 8C11 8.6 8.6 11 8 15C7.4 11 5 8.6 1 8C5 7.4 7.4 5 8 1Z"
                fill={palette[idx % palette.length]}
              />
            </svg>
          );
        })}
      </div>
    );
  }

  // Open margin ripple + mini petal/pollen burst
  const petals = [0, 60, 120, 180, 240, 300];
  return (
    <div
      key={burst.id}
      className="pointer-events-none fixed z-0"
      style={{ left: `${burst.x}px`, top: `${burst.y}px` }}
    >
      <div
        className="nature-margin-ripple absolute h-12 w-12 rounded-full border-2"
        style={{ borderColor: 'var(--nature-ripple-color)' }}
      />
      {petals.map((deg, idx) => {
        const rad = ((deg + 15) * Math.PI) / 180;
        const dist = 22 + (idx % 2) * 12;
        return (
          <svg
            key={idx}
            className="nature-margin-petal absolute h-3 w-3"
            style={
              {
                animationDelay: `${idx * 20}ms`,
                '--burst-x': `${Math.cos(rad) * dist}px`,
                '--burst-y': `${Math.sin(rad) * dist}px`,
                '--drop-rot': `${idx % 2 === 0 ? 140 : -140}deg`,
              } as CSSProperties
            }
            viewBox="0 0 14 14"
            fill="none"
          >
            {idx % 2 === 0 ? (
              <path
                d="M7 1.5C10.5 4.5 10.5 9.5 7 12.5C3.5 9.5 3.5 4.5 7 1.5Z"
                fill={palette[idx % palette.length]}
              />
            ) : (
              <circle cx="7" cy="7" r="3" fill={palette[idx % palette.length]} />
            )}
          </svg>
        );
      })}
    </div>
  );
}

export function NatureBackdrop() {
  const { effectiveAnimationsEnabled, vibe } = useNatureTheme();
  const location = useLocation();
  const rootRef = useRef<HTMLDivElement>(null);

  const [safeLayout, setSafeLayout] = useState<SafeLayout>({
    safeLeft: 0,
    safeBottom: 0,
    sideMargin: 160,
    showMarginCritters: false,
  });
  const [hoveredCritter, setHoveredCritter] = useState<CritterId | null>(null);
  const [activeReactions, setActiveReactions] = useState<Partial<Record<CritterId, number>>>({});
  const [bursts, setBursts] = useState<ActiveBurst[]>([]);

  const safeLeftRef = useRef(0);
  const critterRefs = useRef<Partial<Record<CritterId, SVGSVGElement | null>>>({});
  const butterflyRefs = useRef<(SVGSVGElement | null)[]>([]);
  const fireflyRefs = useRef<(HTMLSpanElement | null)[]>([]);
  const reactionTimersRef = useRef<Partial<Record<CritterId, number>>>({});
  const burstTimersRef = useRef<number[]>([]);
  const burstIdRef = useRef(0);
  const cursorRef = useRef({ x: -9999, y: -9999, active: false });
  const vibeRef = useRef<NatureVibe>(vibe);

  useEffect(() => {
    vibeRef.current = vibe;
  }, [vibe]);

  const setCritterRef = useCallback(
    (id: CritterId) => (el: SVGSVGElement | null) => {
      critterRefs.current[id] = el;
    },
    [],
  );

  // Measure sidebar & safe outer margins so critters never overlap chat bubbles or buttons
  useEffect(() => {
    const measure = () => {
      if (typeof window === 'undefined') return;
      const aside = document.querySelector('aside[data-desktop-sidebar="true"]');
      const asideWidth =
        window.innerWidth >= 1024 && aside
          ? Math.round(aside.getBoundingClientRect().width)
          : 0;
      const isChatbot = location.pathname === '/enrolment/chatbot';
      const safeBottom = isChatbot ? 84 : 0;
      const sideMargin = Math.max(0, (window.innerWidth - asideWidth - 768) / 2);
      const next: SafeLayout = {
        safeLeft: asideWidth,
        safeBottom,
        sideMargin,
        showMarginCritters: sideMargin >= 96,
      };
      safeLeftRef.current = asideWidth;
      setSafeLayout((prev) =>
        prev.safeLeft === next.safeLeft &&
        prev.safeBottom === next.safeBottom &&
        Math.abs(prev.sideMargin - next.sideMargin) < 2 &&
        prev.showMarginCritters === next.showMarginCritters
          ? prev
          : next,
      );
    };

    const rafId = window.requestAnimationFrame(measure);
    window.addEventListener('resize', measure, { passive: true });
    return () => {
      window.cancelAnimationFrame(rafId);
      window.removeEventListener('resize', measure);
    };
  }, [location.pathname]);

  const spawnBurst = useCallback(
    (kind: BurstKind, x: number, y: number, accent?: string) => {
      const id = ++burstIdRef.current;
      setBursts((prev) => [...prev.slice(-(MAX_BURSTS - 1)), { id, kind, x, y, accent }]);
      const timer = window.setTimeout(() => {
        setBursts((prev) => prev.filter((b) => b.id !== id));
      }, BURST_DURATION_MS[kind]);
      burstTimersRef.current.push(timer);
    },
    [],
  );

  const triggerCritter = useCallback(
    (id: CritterId, el: SVGSVGElement) => {
      const existing = reactionTimersRef.current[id];
      if (existing !== undefined) {
        window.clearTimeout(existing);
      }

      setActiveReactions((prev) => ({ ...prev, [id]: (prev[id] ?? 0) + 1 }));
      reactionTimersRef.current[id] = window.setTimeout(() => {
        setActiveReactions((prev) => {
          const next = { ...prev };
          delete next[id];
          return next;
        });
        delete reactionTimersRef.current[id];
      }, REACTION_DURATION_MS[id]);

      const rect = el.getBoundingClientRect();
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;

      if (id === 'bird') {
        spawnBurst('chirp', cx + 10, rect.top + rect.height * 0.3);
      } else if (
        id === 'left-tree' ||
        id === 'right-tree' ||
        id === 'left-bush' ||
        id === 'right-bush'
      ) {
        spawnBurst('leaf-shower', cx, rect.top + rect.height * 0.34);
      } else if (id === 'bunny') {
        spawnBurst('heart-leaf', cx, rect.top + 10, '#F472B6');
      } else if (id === 'fox') {
        spawnBurst('heart-leaf', cx - 4, rect.top + 8, '#FB7185');
      } else if (id === 'squirrel') {
        spawnBurst('acorn-leaf', cx - 4, rect.top + 12);
      } else if (id === 'butterflies') {
        spawnBurst('butterfly-puff', cx, cy);
      }
    },
    [spawnBurst],
  );

  // Clean up transient reactions/bursts when disabled or unmounted
  useEffect(() => {
    if (!effectiveAnimationsEnabled) {
      setHoveredCritter(null);
      setActiveReactions({});
      setBursts([]);
      Object.values(reactionTimersRef.current).forEach((t) => {
        if (t !== undefined) window.clearTimeout(t);
      });
      reactionTimersRef.current = {};
      burstTimersRef.current.forEach((t) => window.clearTimeout(t));
      burstTimersRef.current = [];
    }
  }, [effectiveAnimationsEnabled]);

  useEffect(() => {
    return () => {
      Object.values(reactionTimersRef.current).forEach((t) => {
        if (t !== undefined) window.clearTimeout(t);
      });
      burstTimersRef.current.forEach((t) => window.clearTimeout(t));
    };
  }, []);

  // Combined parallax + cursor-steering butterflies/fireflies rAF loop (zero React re-renders per frame)
  useEffect(() => {
    const el = rootRef.current;
    if (!el) return;

    const resetParallax = () => {
      el.style.setProperty('--nature-px', '0px');
      el.style.setProperty('--nature-py', '0px');
    };

    const width = window.innerWidth;
    const height = window.innerHeight;
    const butterflies = createRoamers(
      ROAMING_BUTTERFLIES.length,
      width,
      height,
      safeLeftRef.current,
      'butterfly',
    );
    const fireflies = createRoamers(
      ROAMING_FIREFLIES.length,
      width,
      height,
      safeLeftRef.current,
      'firefly',
    );

    const applyRoamers = () => {
      butterflies.forEach((r, idx) => {
        const node = butterflyRefs.current[idx];
        if (!node) return;
        const tilt = Math.max(-22, Math.min(22, r.vx * 14));
        const flip = r.vx < -0.05 ? -1 : 1;
        node.style.transform = `translate3d(${r.x.toFixed(1)}px, ${r.y.toFixed(1)}px, 0) scaleX(${flip}) rotate(${tilt.toFixed(1)}deg)`;
      });
      fireflies.forEach((r, idx) => {
        const node = fireflyRefs.current[idx];
        if (!node) return;
        node.style.transform = `translate3d(${r.x.toFixed(1)}px, ${r.y.toFixed(1)}px, 0)`;
      });
    };

    applyRoamers();

    if (!effectiveAnimationsEnabled || typeof window === 'undefined') {
      resetParallax();
      return;
    }

    const isFinePointer =
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(pointer: fine)').matches;

    let targetPx = 0;
    let targetPy = 0;
    let currentPx = 0;
    let currentPy = 0;
    let rafId: number | null = null;
    let lastTime = 0;

    const updateGroup = (
      group: RoamerState[],
      dt: number,
      now: number,
      repelRadius: number,
      repelStrength: number,
      yMinRatio: number,
      yMaxRatio: number,
    ) => {
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const leftBound = safeLeftRef.current + 14;
      const rightBound = Math.max(leftBound + 120, vw - 18);
      const topBound = vh * yMinRatio;
      const bottomBound = vh * yMaxRatio;
      const stepScale = dt / 16;

      for (const r of group) {
        // Gentle layered organic wandering force
        const wanderX = Math.sin(now * r.freqX + r.phaseX) * 0.045;
        const wanderY = Math.cos(now * r.freqY + r.phaseY) * 0.04;
        r.vx += wanderX * stepScale;
        r.vy += wanderY * stepScale;

        // Soft steering away / playful curve around fine pointer cursor
        if (isFinePointer && cursorRef.current.active) {
          const dx = r.x - cursorRef.current.x;
          const dy = r.y - cursorRef.current.y;
          const distSq = dx * dx + dy * dy;
          if (distSq < repelRadius * repelRadius && distSq > 1) {
            const dist = Math.sqrt(distSq);
            const push = (1 - dist / repelRadius) * repelStrength;
            const nx = dx / dist;
            const ny = dy / dist;
            // Slight tangential flutter so critters curve playfully around the pointer
            r.vx += (nx * push - ny * push * 0.42) * stepScale;
            r.vy += (ny * push + nx * push * 0.42) * stepScale;
          }
        }

        // Gentle boundary steering
        if (r.x < leftBound) r.vx += 0.14 * stepScale;
        if (r.x > rightBound) r.vx -= 0.14 * stepScale;
        if (r.y < topBound) r.vy += 0.12 * stepScale;
        if (r.y > bottomBound) r.vy -= 0.12 * stepScale;

        // Dampen and clamp velocity
        const damping = Math.pow(0.965, stepScale);
        r.vx *= damping;
        r.vy *= damping;

        const maxSpeed = r.baseSpeed * 3.1;
        const speed = Math.hypot(r.vx, r.vy);
        if (speed > maxSpeed) {
          r.vx = (r.vx / speed) * maxSpeed;
          r.vy = (r.vy / speed) * maxSpeed;
        } else if (speed < r.baseSpeed * 0.35) {
          r.vx += Math.cos(now * 0.001 + r.phaseX) * 0.08 * stepScale;
          r.vy += Math.sin(now * 0.0012 + r.phaseY) * 0.06 * stepScale;
        }

        r.x += r.vx * stepScale;
        r.y += r.vy * stepScale;
      }
    };

    const tick = (now: number) => {
      if (document.hidden) {
        rafId = null;
        lastTime = 0;
        return;
      }

      const dt = lastTime === 0 ? 16 : Math.min(now - lastTime, 48);
      lastTime = now;

      if (isFinePointer) {
        currentPx += (targetPx - currentPx) * 0.08;
        currentPy += (targetPy - currentPy) * 0.08;
        el.style.setProperty('--nature-px', `${currentPx.toFixed(2)}px`);
        el.style.setProperty('--nature-py', `${currentPy.toFixed(2)}px`);
      }

      if (vibeRef.current !== 'night') {
        updateGroup(butterflies, dt, now, 145, 0.34, 0.32, 0.9);
      }
      updateGroup(fireflies, dt, now, 120, 0.24, 0.24, 0.92);
      applyRoamers();

      rafId = window.requestAnimationFrame(tick);
    };

    const startLoop = () => {
      if (rafId === null && !document.hidden) {
        lastTime = 0;
        rafId = window.requestAnimationFrame(tick);
      }
    };

    const handlePointerMoveParallax = (event: PointerEvent) => {
      if (event.pointerType !== 'mouse') return;
      cursorRef.current = { x: event.clientX, y: event.clientY, active: true };
      const nx = (event.clientX / Math.max(window.innerWidth, 1) - 0.5) * 2;
      const ny = (event.clientY / Math.max(window.innerHeight, 1) - 0.5) * 2;
      targetPx = nx * 12;
      targetPy = ny * 8;
    };

    const handlePointerLeave = () => {
      cursorRef.current.active = false;
      targetPx = 0;
      targetPy = 0;
    };

    const handleVisibilityChange = () => {
      if (document.hidden) {
        if (rafId !== null) {
          window.cancelAnimationFrame(rafId);
          rafId = null;
        }
      } else {
        startLoop();
      }
    };

    startLoop();
    window.addEventListener('pointermove', handlePointerMoveParallax, { passive: true });
    document.addEventListener('mouseleave', handlePointerLeave, { passive: true });
    document.addEventListener('visibilitychange', handleVisibilityChange);

    return () => {
      window.removeEventListener('pointermove', handlePointerMoveParallax);
      document.removeEventListener('mouseleave', handlePointerLeave);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
      }
      resetParallax();
    };
  }, [effectiveAnimationsEnabled]);

  // Passive window delegation for open-margin hover & click interactions (never blocks app UI)
  useEffect(() => {
    if (!effectiveAnimationsEnabled) return;

    const isOpenBackdropEvent = (event: PointerEvent): boolean => {
      if (event.target instanceof Element) {
        const selection = window.getSelection?.()?.toString().trim();
        if (selection) return false;

        if (event.target.closest(BLOCKED_SELECTOR)) {
          return false;
        }

        if (
          event.target !== document.body &&
          event.target !== document.documentElement
        ) {
          const bg = window.getComputedStyle(event.target).backgroundColor;
          if (bg && bg !== 'transparent' && bg !== 'rgba(0, 0, 0, 0)') {
            return false;
          }
        }
      }

      if (event.clientY < 56 || event.clientX < safeLeftRef.current) {
        return false;
      }

      const quietZones = document.querySelectorAll('[data-nature-quiet="true"]');
      for (const zone of quietZones) {
        const r = zone.getBoundingClientRect();
        if (
          event.clientX >= r.left &&
          event.clientX <= r.right &&
          event.clientY >= r.top &&
          event.clientY <= r.bottom
        ) {
          return false;
        }
      }

      const centralCol = document.querySelector('main .max-w-3xl, main .page-container');
      if (centralCol) {
        const r = centralCol.getBoundingClientRect();
        if (
          r.width > 0 &&
          event.clientX >= r.left - 10 &&
          event.clientX <= r.right + 10
        ) {
          return false;
        }
      }

      return true;
    };

    const findCritterAt = (x: number, y: number): { id: CritterId; el: SVGSVGElement } | null => {
      const pad = 6;
      for (const id of HIT_ORDER) {
        const el = critterRefs.current[id];
        if (!el) continue;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        if (
          x >= r.left - pad &&
          x <= r.right + pad &&
          y >= r.top - pad &&
          y <= r.bottom + pad
        ) {
          return { id, el };
        }
      }
      return null;
    };

    const handleMove = (event: PointerEvent) => {
      if (event.pointerType !== 'mouse') return;
      if (!isOpenBackdropEvent(event)) {
        setHoveredCritter((prev) => (prev === null ? prev : null));
        return;
      }
      const hit = findCritterAt(event.clientX, event.clientY);
      const nextId = hit ? hit.id : null;
      setHoveredCritter((prev) => (prev === nextId ? prev : nextId));
    };

    const handleDown = (event: PointerEvent) => {
      if (event.pointerType === 'mouse' && event.button !== 0) return;
      if (!isOpenBackdropEvent(event)) return;

      const hit = findCritterAt(event.clientX, event.clientY);
      if (hit) {
        triggerCritter(hit.id, hit.el);
      } else {
        spawnBurst('margin-ripple', event.clientX, event.clientY);
      }
    };

    const handleLeave = () => {
      setHoveredCritter(null);
    };

    window.addEventListener('pointermove', handleMove, { passive: true });
    window.addEventListener('pointerdown', handleDown, { passive: true });
    document.addEventListener('mouseleave', handleLeave, { passive: true });

    return () => {
      window.removeEventListener('pointermove', handleMove);
      window.removeEventListener('pointerdown', handleDown);
      document.removeEventListener('mouseleave', handleLeave);
    };
  }, [effectiveAnimationsEnabled, spawnBurst, triggerCritter]);

  const { safeLeft, safeBottom, sideMargin, showMarginCritters } = safeLayout;
  const showSidePals = sideMargin >= 120;
  const sidePalOffset = sideMargin >= 165 ? 84 : 58;

  const isReacting = (id: CritterId) => Boolean(activeReactions[id]);
  const reactionKey = (id: CritterId) => activeReactions[id] ?? 0;

  return (
    <div
      ref={rootRef}
      aria-hidden="true"
      className={`nature-animated pointer-events-none fixed inset-0 z-0 select-none overflow-hidden${
        effectiveAnimationsEnabled ? '' : ' nature-paused'
      }`}
    >
      {/* 1. Vibe-aware sky gradient wash */}
      <div
        className="absolute inset-0 transition-opacity duration-500"
        style={{
          background:
            'linear-gradient(to bottom, var(--nature-sky-from), var(--nature-sky-via), var(--nature-sky-to))',
        }}
      />

      {/* 2. Far layer: celestial body, twinkling night stars, drifting clouds, gliding birds */}
      <div className="nature-layer-far absolute inset-0">
        {vibe === 'night' ? (
          <>
            {/* Cozy pastel crescent moon */}
            <svg
              className="absolute -right-2 top-2 h-32 w-32 opacity-85 sm:h-36 sm:w-36"
              viewBox="0 0 140 140"
              fill="none"
            >
              <circle cx="72" cy="68" r="42" fill="#FEF3C7" fillOpacity="0.22" />
              <circle cx="72" cy="68" r="30" fill="#FDE68A" fillOpacity="0.3" />
              <path
                d="M84 44C73 41 60 47 55 58C49 71 55 86 68 92C78 96 89 94 97 87C87 90 75 86 69 76C63 65 66 52 76 46C79 44.5 81.5 44 84 44Z"
                fill="#FEF3C7"
              />
            </svg>

            {/* Twinkling pastel stars */}
            {NIGHT_STARS.map((star, idx) => (
              <svg
                key={idx}
                className="nature-star-twinkle absolute"
                style={
                  {
                    left: star.left,
                    top: star.top,
                    width: `${star.size}px`,
                    height: `${star.size}px`,
                    '--twinkle-duration': star.duration,
                    '--twinkle-delay': star.delay,
                  } as CSSProperties
                }
                viewBox="0 0 16 16"
                fill="none"
              >
                <path
                  d="M8 1C8.6 5 11 7.4 15 8C11 8.6 8.6 11 8 15C7.4 11 5 8.6 1 8C5 7.4 7.4 5 8 1Z"
                  fill="#FEF9C3"
                />
              </svg>
            ))}
          </>
        ) : (
          <svg
            className="absolute -right-6 -top-6 h-40 w-40 opacity-65 sm:h-48 sm:w-48"
            viewBox="0 0 160 160"
            fill="none"
          >
            {vibe === 'golden' && (
              <circle cx="80" cy="80" r="56" fill="#FDBA74" fillOpacity="0.24" />
            )}
            <g className="nature-sun-rays">
              {Array.from({ length: 12 }).map((_, i) => (
                <rect
                  key={i}
                  x="77"
                  y="10"
                  width="6"
                  height="20"
                  rx="3"
                  fill={vibe === 'golden' ? '#FDBA74' : '#FDE68A'}
                  transform={`rotate(${i * 30} 80 80)`}
                />
              ))}
            </g>
            <circle
              cx="80"
              cy="80"
              r="36"
              fill={vibe === 'golden' ? '#FED7AA' : '#FEF3C7'}
            />
            <circle
              cx="80"
              cy="80"
              r="27"
              fill={vibe === 'golden' ? '#FDBA74' : '#FDE68A'}
              fillOpacity="0.88"
            />
          </svg>
        )}

        {/* Drifting clouds */}
        {CLOUDS.map((cloud, idx) => (
          <svg
            key={idx}
            className="nature-cloud absolute left-0"
            style={
              {
                top: cloud.top,
                width: `${cloud.width}px`,
                opacity: cloud.opacity,
                '--cloud-duration': cloud.duration,
                '--cloud-delay': cloud.delay,
              } as CSSProperties
            }
            viewBox="0 0 160 64"
            fill="none"
          >
            <path
              d="M28 52h104c13 0 22-8 22-19 0-10-8-18-18-19-3-12-14-20-27-20-11 0-21 6-26 16-3-2-7-3-11-3-11 0-20 8-22 18C34 26 24 33 24 43c0 5 2 9 4 9z"
              style={{ fill: 'var(--nature-cloud-fill)' }}
            />
            <path
              d="M28 52h104c8 0 15-4 19-10H19c2 6 5 10 9 10z"
              style={{ fill: 'var(--nature-cloud-shade)' }}
              fillOpacity="0.58"
            />
          </svg>
        ))}

        {/* Gliding sky birds */}
        {vibe !== 'night' &&
          GLIDING_BIRDS.map((bird, idx) => (
            <svg
              key={idx}
              className="nature-bird-glide absolute left-0 h-6 w-11 opacity-70"
              style={
                {
                  top: bird.top,
                  '--bird-duration': bird.duration,
                  '--bird-delay': bird.delay,
                } as CSSProperties
              }
              viewBox="0 0 44 24"
              fill="none"
            >
              <g transform={`scale(${bird.scale})`}>
                <path
                  className="nature-bird-wing"
                  d="M4 14C9 5 17 5 22 13C27 5 35 5 40 14"
                  stroke={vibe === 'golden' ? '#EA580C' : bird.color}
                  strokeOpacity="0.45"
                  strokeWidth="2.4"
                  strokeLinecap="round"
                />
                <circle
                  cx="22"
                  cy="13.5"
                  r="2"
                  fill={vibe === 'golden' ? '#EA580C' : bird.color}
                  fillOpacity="0.38"
                />
              </g>
            </svg>
          ))}
      </div>

      {/* 3. Mid layer: full-bleed rolling hills & interactive outer-margin trees/bushes */}
      <div className="nature-layer-mid absolute inset-x-0 bottom-0 h-64 sm:h-72">
        <svg
          className="absolute inset-x-0 bottom-0 h-full w-full"
          viewBox="0 0 1440 280"
          preserveAspectRatio="none"
          fill="none"
        >
          <path
            d="M0 155C180 105 340 190 540 150C740 110 920 175 1130 135C1280 105 1375 125 1440 145V280H0V155Z"
            style={{ fill: 'var(--nature-hill-far)' }}
            fillOpacity="0.68"
          />
          <path
            d="M0 195C210 148 390 232 620 192C850 152 1030 220 1245 178C1340 158 1400 168 1440 182V280H0V195Z"
            style={{ fill: 'var(--nature-hill-mid)' }}
            fillOpacity="0.6"
          />
          <path
            d="M0 232C240 205 460 258 720 232C980 206 1180 252 1440 220V280H0V232Z"
            style={{ fill: 'var(--nature-hill-near)' }}
            fillOpacity="0.54"
          />
        </svg>

        {showMarginCritters && (
          <>
            {/* Left margin blossom tree */}
            <svg
              ref={setCritterRef('left-tree')}
              className={`nature-critter-wrap absolute h-44 w-36 opacity-85${
                hoveredCritter === 'left-tree' ? ' nature-critter-hovered' : ''
              }`}
              style={{ left: `${safeLeft + 4}px`, bottom: `${safeBottom + 4}px` }}
              viewBox="0 0 180 220"
              fill="none"
            >
              <g
                key={`left-tree-${reactionKey('left-tree')}`}
                className={
                  isReacting('left-tree') ? 'nature-foliage-shake' : 'nature-tree-sway'
                }
                style={{ '--sway-duration': '6.8s', '--sway-delay': '-2s' } as CSSProperties}
              >
                {/* Soft pine behind */}
                <rect x="30" y="152" width="11" height="58" rx="4" fill="#B48A64" fillOpacity="0.7" />
                <path d="M35.5 64L64 128H7L35.5 64Z" fill="#6EE7B7" fillOpacity="0.7" />
                <path d="M35.5 92L70 158H1L35.5 92Z" fill="#34D399" fillOpacity="0.6" />
                {/* Blossom tree */}
                <rect x="92" y="138" width="15" height="72" rx="6" fill="#A47551" fillOpacity="0.75" />
                <path d="M99 156L80 138" stroke="#A47551" strokeOpacity="0.65" strokeWidth="5.5" strokeLinecap="round" />
                <circle cx="99" cy="108" r="38" fill="#86EFAC" fillOpacity="0.78" />
                <circle cx="74" cy="122" r="23" fill="#BBF7D0" fillOpacity="0.74" />
                <circle cx="124" cy="118" r="24" fill="#6EE7B7" fillOpacity="0.7" />
                <circle cx="88" cy="96" r="4.4" fill="#F9A8D4" fillOpacity="0.85" />
                <circle cx="115" cy="102" r="4" fill="#FDE68A" fillOpacity="0.88" />
                <circle cx="102" cy="122" r="3.8" fill="#FBCFE8" fillOpacity="0.85" />
              </g>
            </svg>

            {/* Left flowering bush */}
            <svg
              ref={setCritterRef('left-bush')}
              className={`nature-critter-wrap absolute h-16 w-24 opacity-90${
                hoveredCritter === 'left-bush' ? ' nature-critter-hovered' : ''
              }`}
              style={{ left: `${safeLeft + 8}px`, bottom: `${safeBottom + 2}px` }}
              viewBox="0 0 96 64"
              fill="none"
            >
              <g
                key={`left-bush-${reactionKey('left-bush')}`}
                className={isReacting('left-bush') ? 'nature-foliage-shake' : ''}
              >
                <circle cx="28" cy="44" r="16" fill="#6EE7B7" />
                <circle cx="50" cy="36" r="20" fill="#34D399" fillOpacity="0.88" />
                <circle cx="72" cy="46" r="14" fill="#86EFAC" />
                <circle cx="38" cy="36" r="3.6" fill="#F9A8D4" />
                <circle cx="38" cy="36" r="1.4" fill="#FEF08A" />
                <circle cx="62" cy="40" r="3.2" fill="#FDE68A" />
                <circle cx="62" cy="40" r="1.3" fill="#FB923C" />
              </g>
            </svg>

            {/* Right margin meadow pine & rounded tree */}
            <svg
              ref={setCritterRef('right-tree')}
              className={`nature-critter-wrap absolute h-44 w-36 opacity-85${
                hoveredCritter === 'right-tree' ? ' nature-critter-hovered' : ''
              }`}
              style={{ right: '4px', bottom: `${safeBottom + 4}px` }}
              viewBox="0 0 180 220"
              fill="none"
            >
              <g
                key={`right-tree-${reactionKey('right-tree')}`}
                className={
                  isReacting('right-tree') ? 'nature-foliage-shake' : 'nature-tree-sway'
                }
                style={{ '--sway-duration': '7.4s', '--sway-delay': '-1.2s' } as CSSProperties}
              >
                {/* Soft pine */}
                <rect x="132" y="148" width="13" height="62" rx="5" fill="#B48A64" fillOpacity="0.72" />
                <path d="M138.5 52L170 120H107L138.5 52Z" fill="#6EE7B7" fillOpacity="0.72" />
                <path d="M138.5 82L176 154H101L138.5 82Z" fill="#34D399" fillOpacity="0.64" />
                {/* Rounded meadow tree */}
                <rect x="66" y="144" width="14" height="66" rx="5" fill="#A47551" fillOpacity="0.75" />
                <circle cx="73" cy="116" r="34" fill="#86EFAC" fillOpacity="0.76" />
                <circle cx="51" cy="128" r="20" fill="#BBF7D0" fillOpacity="0.74" />
                <circle cx="95" cy="126" r="21" fill="#A7F3D0" fillOpacity="0.72" />
                <circle cx="64" cy="108" r="4" fill="#FDE68A" fillOpacity="0.86" />
                <circle cx="85" cy="112" r="4" fill="#F9A8D4" fillOpacity="0.8" />
              </g>
            </svg>

            {/* Right berry bush */}
            <svg
              ref={setCritterRef('right-bush')}
              className={`nature-critter-wrap absolute h-16 w-24 opacity-90${
                hoveredCritter === 'right-bush' ? ' nature-critter-hovered' : ''
              }`}
              style={{ right: '10px', bottom: `${safeBottom + 2}px` }}
              viewBox="0 0 96 64"
              fill="none"
            >
              <g
                key={`right-bush-${reactionKey('right-bush')}`}
                className={isReacting('right-bush') ? 'nature-foliage-shake' : ''}
              >
                <circle cx="24" cy="46" r="14" fill="#86EFAC" />
                <circle cx="48" cy="36" r="19" fill="#34D399" fillOpacity="0.88" />
                <circle cx="70" cy="45" r="15" fill="#6EE7B7" />
                <circle cx="38" cy="39" r="3" fill="#FB7185" />
                <circle cx="52" cy="31" r="2.8" fill="#F472B6" />
                <circle cx="61" cy="42" r="3" fill="#FBBF24" />
              </g>
            </svg>
          </>
        )}
      </div>

      {/* 4. Near layer: roaming butterflies & fireflies, interactive critters, drifting leaves */}
      <div className="nature-layer-near absolute inset-0">
        {/* Organic cursor-steering butterflies (morning & golden) */}
        <div
          className={`absolute inset-0 transition-opacity duration-500${
            vibe === 'night' ? ' opacity-0' : ' opacity-85'
          }`}
        >
          {ROAMING_BUTTERFLIES.map((bf, idx) => (
            <svg
              key={idx}
              ref={(node) => {
                butterflyRefs.current[idx] = node;
              }}
              className="absolute left-0 top-0 h-7 w-7 will-change-transform"
              style={{ marginLeft: '-14px', marginTop: '-14px' }}
              viewBox="0 0 28 28"
              fill="none"
            >
              <g transform={`scale(${bf.scale})`}>
                <g
                  className="nature-butterfly-wing"
                  style={
                    {
                      '--flap-duration': bf.flap,
                      '--flap-delay': bf.delay,
                    } as CSSProperties
                  }
                >
                  <ellipse cx="9" cy="11" rx="6" ry="5" transform="rotate(-20 9 11)" fill={bf.colorA} />
                  <ellipse cx="19" cy="11" rx="6" ry="5" transform="rotate(20 19 11)" fill={bf.colorA} />
                  <ellipse cx="10" cy="17.5" rx="4.2" ry="3.5" transform="rotate(14 10 17.5)" fill={bf.colorB} />
                  <ellipse cx="18" cy="17.5" rx="4.2" ry="3.5" transform="rotate(-14 18 17.5)" fill={bf.colorB} />
                </g>
                <rect x="13.2" y="9.5" width="1.6" height="10" rx="0.8" fill="#64748B" />
              </g>
            </svg>
          ))}
        </div>

        {/* Organic cursor-steering pollen motes / glowing fireflies */}
        <div className="absolute inset-0">
          {ROAMING_FIREFLIES.map((ff, idx) => {
            const isNight = vibe === 'night';
            const isGolden = vibe === 'golden';
            return (
              <span
                key={idx}
                ref={(node) => {
                  fireflyRefs.current[idx] = node;
                }}
                className="absolute left-0 top-0 block will-change-transform"
                style={{
                  width: `${ff.size + (isNight ? 6 : 2)}px`,
                  height: `${ff.size + (isNight ? 6 : 2)}px`,
                  marginLeft: `${-(ff.size + (isNight ? 6 : 2)) / 2}px`,
                  marginTop: `${-(ff.size + (isNight ? 6 : 2)) / 2}px`,
                }}
              >
                <span
                  className="nature-firefly-glow block h-full w-full rounded-full"
                  style={
                    {
                      background: isNight
                        ? 'radial-gradient(circle, #FEF08A 0%, rgba(250,204,21,0.55) 45%, transparent 72%)'
                        : isGolden
                          ? 'radial-gradient(circle, #FDE68A 0%, rgba(251,146,60,0.4) 50%, transparent 74%)'
                          : 'radial-gradient(circle, #FEF9C3 0%, rgba(251,191,36,0.32) 48%, transparent 72%)',
                      '--glow-duration': ff.duration,
                      '--glow-delay': ff.delay,
                    } as CSSProperties
                  }
                />
              </span>
            );
          })}
        </div>

        {showMarginCritters && (
          <>
            {/* Perched bluebird on left-side branch */}
            <svg
              ref={setCritterRef('bird')}
              className={`nature-critter-wrap absolute h-24 w-28 opacity-90${
                hoveredCritter === 'bird' ? ' nature-critter-hovered' : ''
              }`}
              style={{ left: `${safeLeft}px`, top: '24%' }}
              viewBox="0 0 120 96"
              fill="none"
            >
              {/* Branch */}
              <path
                d="M-6 66C24 62 56 58 94 64"
                stroke="#A47551"
                strokeOpacity="0.68"
                strokeWidth="6"
                strokeLinecap="round"
              />
              <ellipse cx="84" cy="57" rx="10" ry="5" transform="rotate(-22 84 57)" fill="#6EE7B7" fillOpacity="0.85" />
              <ellipse cx="30" cy="56" rx="9" ry="4.5" transform="rotate(-30 30 56)" fill="#86EFAC" fillOpacity="0.85" />
              {/* Perched songbird */}
              <g
                key={`bird-${reactionKey('bird')}`}
                className={
                  isReacting('bird') ? 'nature-bird-flutter-up' : 'nature-bird-bob'
                }
              >
                <path d="M46 58L46 62M55 58L55 62" stroke="#92400E" strokeWidth="1.8" strokeLinecap="round" />
                <path d="M36 48L24 52L34 41Z" fill="#38BDF8" fillOpacity="0.82" />
                <ellipse cx="50" cy="48" rx="14" ry="11" fill="#7DD3FC" fillOpacity="0.92" />
                <ellipse cx="52" cy="51" rx="9" ry="6.5" fill="#FEF3C7" fillOpacity="0.9" />
                <circle cx="59" cy="36" r="9.5" fill="#7DD3FC" fillOpacity="0.96" />
                <path d="M68 34L75 37L68 40Z" fill="#FBBF24" />
                <circle cx="62" cy="34.5" r="1.8" fill="#1E293B" />
                <circle cx="62.7" cy="33.8" r="0.6" fill="#FFFFFF" />
                <ellipse
                  cx="47"
                  cy="47"
                  rx="8"
                  ry="5"
                  transform="rotate(-14 47 47)"
                  fill="#38BDF8"
                  fillOpacity="0.85"
                  className={isReacting('bird') ? 'nature-perched-wing-active' : ''}
                />
              </g>
            </svg>

            {/* Interactive butterfly cluster on right margin */}
            <svg
              ref={setCritterRef('butterflies')}
              className={`nature-critter-wrap absolute h-20 w-24 opacity-90${
                hoveredCritter === 'butterflies' ? ' nature-critter-hovered' : ''
              }`}
              style={{ right: '10px', top: '22%' }}
              viewBox="0 0 96 80"
              fill="none"
            >
              {/* Blossom sprig */}
              <path
                d="M100 62C78 58 60 50 42 36"
                stroke="#86EFAC"
                strokeWidth="3"
                strokeLinecap="round"
              />
              <circle cx="52" cy="42" r="5" fill="#FBCFE8" />
              <circle cx="52" cy="42" r="2" fill="#FDE68A" />
              <circle cx="68" cy="51" r="4.5" fill="#FDE68A" />
              <circle cx="68" cy="51" r="1.8" fill="#FB923C" />
              {/* 3 clustered butterflies */}
              <g
                key={`bf-cluster-${reactionKey('butterflies')}`}
                className={isReacting('butterflies') ? 'nature-cluster-scatter' : ''}
              >
                <g transform="translate(18 14)">
                  <g className="nature-butterfly-wing" style={{ '--flap-duration': '0.26s' } as CSSProperties}>
                    <ellipse cx="7" cy="8" rx="5" ry="4" fill="#F9A8D4" />
                    <ellipse cx="15" cy="8" rx="5" ry="4" fill="#F9A8D4" />
                    <ellipse cx="8" cy="13" rx="3.4" ry="2.8" fill="#FBCFE8" />
                    <ellipse cx="14" cy="13" rx="3.4" ry="2.8" fill="#FBCFE8" />
                  </g>
                </g>
                <g transform="translate(46 6)">
                  <g className="nature-butterfly-wing" style={{ '--flap-duration': '0.22s', '--flap-delay': '-0.1s' } as CSSProperties}>
                    <ellipse cx="6" cy="7" rx="4.4" ry="3.6" fill="#93C5FD" />
                    <ellipse cx="13" cy="7" rx="4.4" ry="3.6" fill="#93C5FD" />
                    <ellipse cx="7" cy="11.5" rx="3" ry="2.4" fill="#BAE6FD" />
                    <ellipse cx="12" cy="11.5" rx="3" ry="2.4" fill="#BAE6FD" />
                  </g>
                </g>
                <g transform="translate(64 26)">
                  <g className="nature-butterfly-wing" style={{ '--flap-duration': '0.28s', '--flap-delay': '-0.05s' } as CSSProperties}>
                    <ellipse cx="5.5" cy="6.5" rx="4" ry="3.2" fill="#FDE68A" />
                    <ellipse cx="12" cy="6.5" rx="4" ry="3.2" fill="#FDE68A" />
                    <ellipse cx="6.2" cy="10.5" rx="2.8" ry="2.2" fill="#FEF3C7" />
                    <ellipse cx="11.2" cy="10.5" rx="2.8" ry="2.2" fill="#FEF3C7" />
                  </g>
                </g>
              </g>
            </svg>

            {/* Playful squirrel holding an acorn peeking from right edge */}
            <svg
              ref={setCritterRef('squirrel')}
              className={`nature-critter-wrap absolute h-24 w-24 opacity-90${
                hoveredCritter === 'squirrel' ? ' nature-critter-hovered' : ''
              }`}
              style={{ right: '0px', top: '44%' }}
              viewBox="0 0 96 96"
              fill="none"
            >
              {/* Small branch */}
              <path
                d="M100 68C76 66 52 64 28 68"
                stroke="#A47551"
                strokeOpacity="0.68"
                strokeWidth="6"
                strokeLinecap="round"
              />
              <ellipse cx="38" cy="61" rx="8" ry="4" transform="rotate(-18 38 61)" fill="#86EFAC" />
              {/* Squirrel body */}
              <g
                key={`sq-${reactionKey('squirrel')}`}
                className={isReacting('squirrel') ? 'nature-squirrel-scurry' : ''}
              >
                {/* Bushy tail */}
                <g className="nature-squirrel-tail">
                  <path
                    d="M60 58C76 58 84 44 82 28C80 18 70 18 65 26C61 32 60 44 56 54Z"
                    fill="#D97706"
                    fillOpacity="0.88"
                  />
                  <path
                    d="M72 24C77 25 78 36 72 46"
                    stroke="#FDE68A"
                    strokeOpacity="0.55"
                    strokeWidth="3"
                    strokeLinecap="round"
                  />
                </g>
                {/* Body */}
                <ellipse cx="52" cy="54" rx="12" ry="11" fill="#EA580C" fillOpacity="0.88" />
                <ellipse cx="48" cy="56" rx="7" ry="6.5" fill="#FFEDD5" />
                {/* Ears */}
                <ellipse cx="45" cy="30" rx="3.4" ry="5.5" transform="rotate(-10 45 30)" fill="#EA580C" />
                <ellipse cx="56" cy="30" rx="3.4" ry="5.5" transform="rotate(10 56 30)" fill="#EA580C" />
                {/* Head */}
                <circle cx="50" cy="39" r="9.5" fill="#EA580C" fillOpacity="0.92" />
                <circle cx="46" cy="38" r="1.5" fill="#1E293B" />
                <circle cx="53.5" cy="38" r="1.5" fill="#1E293B" />
                <circle cx="49" cy="41.5" r="1.4" fill="#7C2D12" />
                <circle cx="43.5" cy="41.2" r="1.8" fill="#FBCFE8" fillOpacity="0.7" />
                {/* Acorn held in paws */}
                <ellipse cx="41" cy="53" rx="3.8" ry="4.6" fill="#D97706" />
                <path d="M36.8 50.6C36.8 48.2 38.6 47 41 47C43.4 47 45.2 48.2 45.2 50.6Z" fill="#78350F" />
              </g>
            </svg>

            {showSidePals && (
              <>
                {/* Friendly baby bunny on lower-left margin */}
                <svg
                  ref={setCritterRef('bunny')}
                  className={`nature-critter-wrap absolute h-20 w-20 opacity-95${
                    hoveredCritter === 'bunny' ? ' nature-critter-hovered' : ''
                  }`}
                  style={{ left: `${safeLeft + sidePalOffset}px`, bottom: `${safeBottom + 4}px` }}
                  viewBox="0 0 88 80"
                  fill="none"
                >
                  <g
                    key={`bunny-${reactionKey('bunny')}`}
                    className={isReacting('bunny') ? 'nature-bunny-hop' : ''}
                  >
                    <circle cx="12" cy="64" r="3.4" fill="#F9A8D4" fillOpacity="0.88" />
                    <circle cx="12" cy="64" r="1.3" fill="#FDE68A" />
                    <circle cx="76" cy="66" r="3" fill="#FDE68A" fillOpacity="0.9" />
                    <circle cx="76" cy="66" r="1.2" fill="#FB923C" />
                    <g className="nature-bunny-ear">
                      <ellipse cx="38" cy="24" rx="5" ry="13" transform="rotate(-10 38 24)" fill="#FFFFFF" />
                      <ellipse cx="38" cy="25" rx="2.4" ry="8" transform="rotate(-10 38 25)" fill="#FBCFE8" />
                    </g>
                    <ellipse cx="49" cy="23" rx="5" ry="13" transform="rotate(8 49 23)" fill="#FFFFFF" />
                    <ellipse cx="49" cy="24" rx="2.4" ry="8" transform="rotate(8 49 24)" fill="#FBCFE8" />
                    <circle cx="30" cy="60" r="6" fill="#FFFFFF" />
                    <ellipse cx="44" cy="57" rx="14" ry="13" fill="#FFFFFF" />
                    <circle cx="45" cy="40" r="12" fill="#FFFFFF" />
                    <circle cx="41" cy="39" r="1.6" fill="#334155" />
                    <circle cx="50" cy="39" r="1.6" fill="#334155" />
                    <circle cx="45.5" cy="42.5" r="1.6" fill="#F472B6" />
                    <circle cx="37.5" cy="42.5" r="2.2" fill="#FBCFE8" fillOpacity="0.7" />
                    <circle cx="53.5" cy="42.5" r="2.2" fill="#FBCFE8" fillOpacity="0.7" />
                  </g>
                </svg>

                {/* Cheerful baby fox on lower-right margin */}
                <svg
                  ref={setCritterRef('fox')}
                  className={`nature-critter-wrap absolute h-20 w-24 opacity-95${
                    hoveredCritter === 'fox' ? ' nature-critter-hovered' : ''
                  }`}
                  style={{ right: `${sidePalOffset}px`, bottom: `${safeBottom + 4}px` }}
                  viewBox="0 0 112 80"
                  fill="none"
                >
                  <g
                    key={`fox-${reactionKey('fox')}`}
                    className={isReacting('fox') ? 'nature-fox-happy' : ''}
                  >
                    <g
                      className={
                        isReacting('fox') ? 'nature-fox-tail-excited' : 'nature-fox-tail'
                      }
                    >
                      <path d="M68 62C84 62 96 52 98 39C88 37 78 44 70 54Z" fill="#FDBA74" />
                      <path d="M90 42C94 40 97 39 98 39C96 46 93 51 89 54C88 49 88 45 90 42Z" fill="#FFFFFF" />
                    </g>
                    <ellipse cx="56" cy="58" rx="18" ry="12" fill="#FB923C" fillOpacity="0.88" />
                    <ellipse cx="52" cy="60" rx="9" ry="7.5" fill="#FFF7ED" />
                    <path d="M36 39L32 22L47 33Z" fill="#FB923C" fillOpacity="0.92" />
                    <path d="M37 37L34.5 26L44 33Z" fill="#FFEDD5" />
                    <path d="M56 33L66 22L64 39Z" fill="#FB923C" fillOpacity="0.92" />
                    <path d="M57.5 33L63.5 26L62 37Z" fill="#FFEDD5" />
                    <ellipse cx="50" cy="43" rx="15" ry="12" fill="#FB923C" fillOpacity="0.92" />
                    <path d="M35 45C40 42 46 44 50 51C54 44 60 42 65 45C61 53 55 56 50 56C45 56 39 53 35 45Z" fill="#FFF7ED" />
                    <circle cx="44" cy="42" r="1.6" fill="#1E293B" />
                    <circle cx="56" cy="42" r="1.6" fill="#1E293B" />
                    <circle cx="50" cy="47.5" r="2" fill="#334155" />
                    <circle cx="39.5" cy="46.5" r="2" fill="#FBCFE8" fillOpacity="0.65" />
                    <circle cx="60.5" cy="46.5" r="2" fill="#FBCFE8" fillOpacity="0.65" />
                  </g>
                </svg>
              </>
            )}
          </>
        )}

        {/* Drifting pastel leaves & petals */}
        {DRIFTING_LEAVES.map((leaf, idx) => (
          <svg
            key={idx}
            className="nature-leaf absolute top-0"
            style={
              {
                left: leaf.left,
                width: `${leaf.size}px`,
                height: `${leaf.size}px`,
                '--leaf-duration': leaf.duration,
                '--leaf-delay': leaf.delay,
              } as CSSProperties
            }
            viewBox="0 0 20 20"
            fill="none"
          >
            <path
              d="M3 17C3 9 9 3 17 3C17 11 11 17 3 17Z"
              fill={
                vibe === 'night'
                  ? idx % 2 === 0
                    ? '#A5B4FC'
                    : '#99F6E4'
                  : vibe === 'golden'
                    ? idx % 2 === 0
                      ? '#FDBA74'
                      : '#FDE68A'
                    : leaf.color
              }
              fillOpacity="0.72"
            />
            <path
              d="M4.5 15.5C8 12 12 8 15.5 4.5"
              stroke="#FFFFFF"
              strokeOpacity="0.65"
              strokeWidth="1.2"
              strokeLinecap="round"
            />
          </svg>
        ))}

        {/* Transient critter & open-margin tap bursts */}
        {bursts.map((burst) => renderBurst(burst, vibe))}
      </div>

      {/* 5. Soft radial readability veil over the central workspace */}
      <div
        className="absolute inset-0"
        style={{
          background:
            'radial-gradient(ellipse 68% 72% at 50% 44%, var(--nature-veil-core), var(--nature-veil-mid) 70%, transparent 100%)',
        }}
      />
    </div>
  );
}
