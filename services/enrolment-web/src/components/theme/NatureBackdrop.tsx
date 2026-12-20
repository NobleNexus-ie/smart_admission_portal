import { useEffect, useRef, type CSSProperties } from 'react';
import { useNatureTheme } from './NatureThemeContext';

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

export function NatureBackdrop() {
  const { effectiveAnimationsEnabled } = useNatureTheme();
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = rootRef.current;
    if (!el) return;

    const resetParallax = () => {
      el.style.setProperty('--nature-px', '0px');
      el.style.setProperty('--nature-py', '0px');
    };

    if (
      !effectiveAnimationsEnabled ||
      typeof window === 'undefined' ||
      typeof window.matchMedia !== 'function' ||
      !window.matchMedia('(pointer: fine)').matches
    ) {
      resetParallax();
      return;
    }

    let targetX = 0;
    let targetY = 0;
    let currentX = 0;
    let currentY = 0;
    let rafId: number | null = null;

    const tick = () => {
      currentX += (targetX - currentX) * 0.08;
      currentY += (targetY - currentY) * 0.08;

      el.style.setProperty('--nature-px', `${currentX.toFixed(2)}px`);
      el.style.setProperty('--nature-py', `${currentY.toFixed(2)}px`);

      if (Math.abs(targetX - currentX) > 0.05 || Math.abs(targetY - currentY) > 0.05) {
        rafId = window.requestAnimationFrame(tick);
      } else {
        rafId = null;
      }
    };

    const handlePointerMove = (event: PointerEvent) => {
      if (event.pointerType !== 'mouse') return;
      const nx = (event.clientX / Math.max(window.innerWidth, 1) - 0.5) * 2;
      const ny = (event.clientY / Math.max(window.innerHeight, 1) - 0.5) * 2;
      targetX = nx * 12;
      targetY = ny * 8;
      if (rafId === null) {
        rafId = window.requestAnimationFrame(tick);
      }
    };

    const handlePointerLeave = () => {
      targetX = 0;
      targetY = 0;
      if (rafId === null) {
        rafId = window.requestAnimationFrame(tick);
      }
    };

    window.addEventListener('pointermove', handlePointerMove, { passive: true });
    document.addEventListener('mouseleave', handlePointerLeave, { passive: true });

    return () => {
      window.removeEventListener('pointermove', handlePointerMove);
      document.removeEventListener('mouseleave', handlePointerLeave);
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
      }
      resetParallax();
    };
  }, [effectiveAnimationsEnabled]);

  return (
    <div
      ref={rootRef}
      aria-hidden="true"
      className={`nature-animated pointer-events-none fixed inset-0 z-0 select-none overflow-hidden${
        effectiveAnimationsEnabled ? '' : ' nature-paused'
      }`}
    >
      {/* 1. Pastel sky gradient wash */}
      <div className="absolute inset-0 bg-gradient-to-b from-sky-50/90 via-emerald-50/35 to-amber-50/45" />

      {/* 2. Far layer: soft pastel sun, drifting clouds, gliding birds */}
      <div className="nature-layer-far absolute inset-0">
        {/* Pastel sun in top-right */}
        <svg
          className="absolute -right-6 -top-6 h-40 w-40 opacity-60 sm:h-48 sm:w-48"
          viewBox="0 0 160 160"
          fill="none"
        >
          <g className="nature-sun-rays">
            {Array.from({ length: 12 }).map((_, i) => (
              <rect
                key={i}
                x="77"
                y="10"
                width="6"
                height="20"
                rx="3"
                fill="#FDE68A"
                transform={`rotate(${i * 30} 80 80)`}
              />
            ))}
          </g>
          <circle cx="80" cy="80" r="36" fill="#FEF3C7" />
          <circle cx="80" cy="80" r="27" fill="#FDE68A" fillOpacity="0.85" />
        </svg>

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
              fill="#FFFFFF"
            />
            <path
              d="M28 52h104c8 0 15-4 19-10H19c2 6 5 10 9 10z"
              fill="#E0F2FE"
              fillOpacity="0.55"
            />
          </svg>
        ))}

        {/* Gliding sky birds */}
        {GLIDING_BIRDS.map((bird, idx) => (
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
                stroke={bird.color}
                strokeOpacity="0.45"
                strokeWidth="2.4"
                strokeLinecap="round"
              />
              <circle cx="22" cy="13.5" r="2" fill={bird.color} fillOpacity="0.38" />
            </g>
          </svg>
        ))}
      </div>

      {/* 3. Mid layer: rolling pastel hills & margin trees */}
      <div className="nature-layer-mid absolute inset-x-0 bottom-0 h-64 sm:h-72">
        <svg
          className="absolute inset-x-0 bottom-0 h-full w-full"
          viewBox="0 0 1440 280"
          preserveAspectRatio="none"
          fill="none"
        >
          {/* Distant sage hill */}
          <path
            d="M0 155C180 105 340 190 540 150C740 110 920 175 1130 135C1280 105 1375 125 1440 145V280H0V155Z"
            fill="#DCFCE7"
            fillOpacity="0.65"
          />
          {/* Mid mint hill */}
          <path
            d="M0 195C210 148 390 232 620 192C850 152 1030 220 1245 178C1340 158 1400 168 1440 182V280H0V195Z"
            fill="#BBF7D0"
            fillOpacity="0.58"
          />
          {/* Foreground meadow hill */}
          <path
            d="M0 232C240 205 460 258 720 232C980 206 1180 252 1440 220V280H0V232Z"
            fill="#A7F3D0"
            fillOpacity="0.5"
          />
        </svg>

        {/* Left margin storybook trees */}
        <svg
          className="absolute -bottom-2 left-2 h-48 w-44 opacity-80 sm:left-4 sm:h-56 sm:w-52"
          viewBox="0 0 210 220"
          fill="none"
        >
          {/* Soft pine behind */}
          <g
            className="nature-tree-sway"
            style={{ '--sway-duration': '7.2s', '--sway-delay': '-1s' } as CSSProperties}
          >
            <rect x="44" y="152" width="12" height="58" rx="4" fill="#B48A64" fillOpacity="0.7" />
            <path d="M50 58L82 126H18L50 58Z" fill="#6EE7B7" fillOpacity="0.7" />
            <path d="M50 88L88 158H12L50 88Z" fill="#34D399" fillOpacity="0.6" />
          </g>
          {/* Rounded blossom tree */}
          <g
            className="nature-tree-sway"
            style={{ '--sway-duration': '6.4s', '--sway-delay': '-3s' } as CSSProperties}
          >
            <rect x="112" y="138" width="16" height="72" rx="6" fill="#A47551" fillOpacity="0.72" />
            <path d="M120 156L100 138" stroke="#A47551" strokeOpacity="0.65" strokeWidth="6" strokeLinecap="round" />
            <circle cx="120" cy="108" r="40" fill="#86EFAC" fillOpacity="0.75" />
            <circle cx="94" cy="122" r="24" fill="#BBF7D0" fillOpacity="0.72" />
            <circle cx="146" cy="118" r="26" fill="#6EE7B7" fillOpacity="0.68" />
            <circle cx="108" cy="96" r="4.5" fill="#F9A8D4" fillOpacity="0.78" />
            <circle cx="136" cy="102" r="4" fill="#FDE68A" fillOpacity="0.82" />
            <circle cx="124" cy="122" r="3.8" fill="#FBCFE8" fillOpacity="0.82" />
          </g>
        </svg>

        {/* Right margin storybook trees */}
        <svg
          className="absolute -bottom-2 right-2 h-48 w-44 opacity-80 sm:right-4 sm:h-56 sm:w-52"
          viewBox="0 0 210 220"
          fill="none"
        >
          {/* Soft pine */}
          <g
            className="nature-tree-sway"
            style={{ '--sway-duration': '7.6s', '--sway-delay': '-2.5s' } as CSSProperties}
          >
            <rect x="148" y="148" width="14" height="62" rx="5" fill="#B48A64" fillOpacity="0.7" />
            <path d="M155 46L190 118H120L155 46Z" fill="#6EE7B7" fillOpacity="0.7" />
            <path d="M155 78L196 154H114L155 78Z" fill="#34D399" fillOpacity="0.62" />
          </g>
          {/* Rounded meadow tree */}
          <g
            className="nature-tree-sway"
            style={{ '--sway-duration': '6.2s', '--sway-delay': '-0.8s' } as CSSProperties}
          >
            <rect x="78" y="144" width="14" height="66" rx="5" fill="#A47551" fillOpacity="0.72" />
            <circle cx="85" cy="116" r="35" fill="#86EFAC" fillOpacity="0.72" />
            <circle cx="62" cy="128" r="21" fill="#BBF7D0" fillOpacity="0.72" />
            <circle cx="108" cy="126" r="22" fill="#A7F3D0" fillOpacity="0.7" />
            <circle cx="76" cy="108" r="4" fill="#FDE68A" fillOpacity="0.82" />
            <circle cx="98" cy="112" r="4" fill="#F9A8D4" fillOpacity="0.76" />
          </g>
        </svg>
      </div>

      {/* 4. Near layer: perched bird, baby bunny, baby fox, drifting leaves */}
      <div className="nature-layer-near absolute inset-0">
        {/* Perched bluebird on a left-side branch */}
        <svg
          className="absolute left-0 top-28 hidden h-24 w-32 opacity-80 sm:block"
          viewBox="0 0 128 96"
          fill="none"
        >
          {/* Branch */}
          <path
            d="M-6 66C24 62 56 58 96 64"
            stroke="#A47551"
            strokeOpacity="0.62"
            strokeWidth="6"
            strokeLinecap="round"
          />
          <ellipse cx="86" cy="57" rx="10" ry="5" transform="rotate(-22 86 57)" fill="#6EE7B7" fillOpacity="0.8" />
          <ellipse cx="32" cy="56" rx="9" ry="4.5" transform="rotate(-30 32 56)" fill="#86EFAC" fillOpacity="0.8" />
          {/* Perched songbird */}
          <g className="nature-bird-bob">
            <path d="M46 58L46 62M55 58L55 62" stroke="#92400E" strokeWidth="1.8" strokeLinecap="round" />
            <path d="M36 48L24 52L34 41Z" fill="#38BDF8" fillOpacity="0.75" />
            <ellipse cx="50" cy="48" rx="14" ry="11" fill="#7DD3FC" fillOpacity="0.88" />
            <ellipse cx="52" cy="51" rx="9" ry="6.5" fill="#FEF3C7" fillOpacity="0.85" />
            <circle cx="59" cy="36" r="9.5" fill="#7DD3FC" fillOpacity="0.92" />
            <path d="M68 34L75 37L68 40Z" fill="#FBBF24" />
            <circle cx="62" cy="34.5" r="1.8" fill="#1E293B" />
            <circle cx="62.7" cy="33.8" r="0.6" fill="#FFFFFF" />
            <ellipse cx="47" cy="47" rx="8" ry="5" transform="rotate(-14 47 47)" fill="#38BDF8" fillOpacity="0.78" />
          </g>
        </svg>

        {/* Friendly baby bunny on the lower-left hill */}
        <svg
          className="absolute bottom-1 left-24 hidden h-20 w-24 opacity-85 md:block"
          viewBox="0 0 96 80"
          fill="none"
        >
          {/* Little flowers */}
          <circle cx="14" cy="64" r="3.5" fill="#F9A8D4" fillOpacity="0.85" />
          <circle cx="14" cy="64" r="1.4" fill="#FDE68A" />
          <circle cx="80" cy="66" r="3.2" fill="#FDE68A" fillOpacity="0.88" />
          <circle cx="80" cy="66" r="1.3" fill="#FB923C" />
          {/* Bunny ears */}
          <g className="nature-bunny-ear">
            <ellipse cx="41" cy="24" rx="5" ry="13" transform="rotate(-10 41 24)" fill="#FFFFFF" />
            <ellipse cx="41" cy="25" rx="2.4" ry="8" transform="rotate(-10 41 25)" fill="#FBCFE8" />
          </g>
          <ellipse cx="52" cy="23" rx="5" ry="13" transform="rotate(8 52 23)" fill="#FFFFFF" />
          <ellipse cx="52" cy="24" rx="2.4" ry="8" transform="rotate(8 52 24)" fill="#FBCFE8" />
          {/* Bunny body & tail */}
          <circle cx="33" cy="60" r="6" fill="#FFFFFF" />
          <ellipse cx="47" cy="57" rx="14" ry="13" fill="#FFFFFF" />
          <circle cx="48" cy="40" r="12" fill="#FFFFFF" />
          <circle cx="44" cy="39" r="1.6" fill="#334155" />
          <circle cx="53" cy="39" r="1.6" fill="#334155" />
          <circle cx="48.5" cy="42.5" r="1.6" fill="#F472B6" />
          <circle cx="40.5" cy="42.5" r="2.2" fill="#FBCFE8" fillOpacity="0.7" />
          <circle cx="56.5" cy="42.5" r="2.2" fill="#FBCFE8" fillOpacity="0.7" />
        </svg>

        {/* Cheerful baby fox resting near the lower-right tree */}
        <svg
          className="absolute bottom-1 right-28 hidden h-20 w-28 opacity-85 md:block"
          viewBox="0 0 112 80"
          fill="none"
        >
          {/* Tail */}
          <g className="nature-fox-tail">
            <path
              d="M68 62C84 62 96 52 98 39C88 37 78 44 70 54Z"
              fill="#FDBA74"
            />
            <path
              d="M90 42C94 40 97 39 98 39C96 46 93 51 89 54C88 49 88 45 90 42Z"
              fill="#FFFFFF"
            />
          </g>
          {/* Body */}
          <ellipse cx="56" cy="58" rx="18" ry="12" fill="#FB923C" fillOpacity="0.82" />
          <ellipse cx="52" cy="60" rx="9" ry="7.5" fill="#FFF7ED" />
          {/* Ears */}
          <path d="M36 39L32 22L47 33Z" fill="#FB923C" fillOpacity="0.88" />
          <path d="M37 37L34.5 26L44 33Z" fill="#FFEDD5" />
          <path d="M56 33L66 22L64 39Z" fill="#FB923C" fillOpacity="0.88" />
          <path d="M57.5 33L63.5 26L62 37Z" fill="#FFEDD5" />
          {/* Head */}
          <ellipse cx="50" cy="43" rx="15" ry="12" fill="#FB923C" fillOpacity="0.88" />
          <path d="M35 45C40 42 46 44 50 51C54 44 60 42 65 45C61 53 55 56 50 56C45 56 39 53 35 45Z" fill="#FFF7ED" />
          <circle cx="44" cy="42" r="1.6" fill="#1E293B" />
          <circle cx="56" cy="42" r="1.6" fill="#1E293B" />
          <circle cx="50" cy="47.5" r="2" fill="#334155" />
          <circle cx="39.5" cy="46.5" r="2" fill="#FBCFE8" fillOpacity="0.65" />
          <circle cx="60.5" cy="46.5" r="2" fill="#FBCFE8" fillOpacity="0.65" />
        </svg>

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
              fill={leaf.color}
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
      </div>

      {/* 5. Soft radial readability veil over the central workspace */}
      <div
        className="absolute inset-0"
        style={{
          background:
            'radial-gradient(ellipse 68% 72% at 50% 44%, rgba(255, 255, 255, 0.72), rgba(255, 255, 255, 0.22) 70%, transparent 100%)',
        }}
      />
    </div>
  );
}
