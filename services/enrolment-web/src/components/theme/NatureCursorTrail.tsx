import { useEffect, useRef } from 'react';
import { useNatureTheme } from './NatureThemeContext';

type ParticleKind = 'petal' | 'pollen' | 'sparkle';

interface TrailParticle {
  x: number;
  y: number;
  vx: number;
  vy: number;
  size: number;
  rotation: number;
  vr: number;
  life: number;
  maxLife: number;
  color: string;
  kind: ParticleKind;
}

const PALETTE = [
  '#F472B6', // blossom pink
  '#FBBF24', // dandelion gold
  '#34D399', // mint leaf
  '#38BDF8', // sky blue
  '#A78BFA', // lavender
  '#FB923C', // warm peach
] as const;

const KINDS: readonly ParticleKind[] = ['petal', 'pollen', 'sparkle'];
const MAX_PARTICLES = 32;
const SPAWN_INTERVAL_MS = 32;
const MIN_SPAWN_DISTANCE_PX = 10;

const FOCUS_HEAVY_ACTIVE_SELECTOR =
  'input, textarea, select, [contenteditable="true"], [role="combobox"], [role="listbox"], [role="dialog"]';
const FOCUS_HEAVY_TARGET_SELECTOR =
  'input, textarea, select, [contenteditable="true"], [data-nature-quiet="true"]';

function isFocusHeavyState(target?: EventTarget | null): boolean {
  if (typeof document === 'undefined') return false;
  const active = document.activeElement;
  if (
    active &&
    active !== document.body &&
    (active.matches(FOCUS_HEAVY_ACTIVE_SELECTOR) || active.closest('[data-nature-quiet="true"]'))
  ) {
    return true;
  }
  if (target instanceof Element && target.closest(FOCUS_HEAVY_TARGET_SELECTOR)) {
    return true;
  }
  return false;
}

function drawPetal(ctx: CanvasRenderingContext2D, size: number) {
  ctx.beginPath();
  ctx.moveTo(0, -size);
  ctx.quadraticCurveTo(size * 0.9, -size * 0.15, 0, size);
  ctx.quadraticCurveTo(-size * 0.9, -size * 0.15, 0, -size);
  ctx.closePath();
  ctx.fill();
}

function drawSparkle(ctx: CanvasRenderingContext2D, size: number) {
  const inner = size * 0.34;
  ctx.beginPath();
  for (let i = 0; i < 8; i += 1) {
    const angle = (i * Math.PI) / 4;
    const r = i % 2 === 0 ? size : inner;
    const px = Math.cos(angle) * r;
    const py = Math.sin(angle) * r;
    if (i === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  }
  ctx.closePath();
  ctx.fill();
}

export function NatureCursorTrail() {
  const { effectiveAnimationsEnabled } = useNatureTheme();
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const clearCanvas = () => {
      ctx.save();
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.restore();
    };

    const isTouchOnly =
      typeof window === 'undefined' ||
      typeof window.matchMedia !== 'function' ||
      window.matchMedia('(pointer: coarse)').matches ||
      window.matchMedia('(hover: none)').matches;

    if (!effectiveAnimationsEnabled || isTouchOnly) {
      clearCanvas();
      return;
    }

    const particles: TrailParticle[] = [];
    let rafId: number | null = null;
    let lastFrameTime = 0;
    let lastSpawnTime = 0;
    let lastSpawnX = -999;
    let lastSpawnY = -999;
    let colorIdx = 0;
    let kindIdx = 0;
    let spawningAllowed = !isFocusHeavyState();

    const resize = () => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const width = window.innerWidth;
      const height = window.innerHeight;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      canvas.style.width = `${width}px`;
      canvas.style.height = `${height}px`;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    resize();

    const step = (now: number) => {
      const dt = lastFrameTime === 0 ? 16 : Math.min(now - lastFrameTime, 48);
      lastFrameTime = now;

      ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);

      for (let i = particles.length - 1; i >= 0; i -= 1) {
        const p = particles[i];
        p.life += dt;
        if (p.life >= p.maxLife) {
          particles.splice(i, 1);
          continue;
        }

        const progress = p.life / p.maxLife;
        const fade = 1 - progress;
        const alpha = fade * fade * 0.72;
        const scale = 0.45 + fade * 0.55;

        p.x += p.vx * (dt / 16) + Math.sin(progress * Math.PI * 2 + p.rotation) * 0.2;
        p.y += p.vy * (dt / 16);
        p.rotation += p.vr * (dt / 16);

        ctx.save();
        ctx.globalAlpha = alpha;
        ctx.fillStyle = p.color;
        ctx.translate(p.x, p.y);
        ctx.rotate(p.rotation);
        ctx.scale(scale, scale);

        if (p.kind === 'petal') {
          drawPetal(ctx, p.size);
        } else if (p.kind === 'sparkle') {
          drawSparkle(ctx, p.size);
        } else {
          ctx.beginPath();
          ctx.arc(0, 0, p.size * 0.58, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.restore();
      }

      if (particles.length > 0) {
        rafId = window.requestAnimationFrame(step);
      } else {
        rafId = null;
        lastFrameTime = 0;
        ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);
      }
    };

    const ensureLoop = () => {
      if (rafId === null && particles.length > 0) {
        lastFrameTime = 0;
        rafId = window.requestAnimationFrame(step);
      }
    };

    const handlePointerMove = (event: PointerEvent) => {
      if (event.pointerType !== 'mouse') return;
      if (!spawningAllowed || isFocusHeavyState(event.target)) return;

      const now = performance.now();
      if (now - lastSpawnTime < SPAWN_INTERVAL_MS) return;

      const dx = event.clientX - lastSpawnX;
      const dy = event.clientY - lastSpawnY;
      if (dx * dx + dy * dy < MIN_SPAWN_DISTANCE_PX * MIN_SPAWN_DISTANCE_PX) {
        return;
      }

      lastSpawnTime = now;
      lastSpawnX = event.clientX;
      lastSpawnY = event.clientY;

      if (particles.length >= MAX_PARTICLES) {
        particles.shift();
      }

      const kind = KINDS[kindIdx % KINDS.length];
      kindIdx += 1;
      const color = PALETTE[colorIdx % PALETTE.length];
      colorIdx += 1;

      particles.push({
        x: event.clientX + (Math.random() - 0.5) * 6,
        y: event.clientY + (Math.random() - 0.5) * 6,
        vx: (Math.random() - 0.5) * 0.55,
        vy: 0.35 + Math.random() * 0.55,
        size: kind === 'pollen' ? 5 + Math.random() * 3 : 5.5 + Math.random() * 3.5,
        rotation: Math.random() * Math.PI * 2,
        vr: (Math.random() - 0.5) * 0.08,
        life: 0,
        maxLife: 580 + Math.random() * 240,
        color,
        kind,
      });

      ensureLoop();
    };

    const handleFocusChange = () => {
      spawningAllowed = !isFocusHeavyState();
    };

    window.addEventListener('resize', resize, { passive: true });
    window.addEventListener('pointermove', handlePointerMove, { passive: true });
    document.addEventListener('focusin', handleFocusChange, true);
    document.addEventListener('focusout', handleFocusChange, true);

    return () => {
      window.removeEventListener('resize', resize);
      window.removeEventListener('pointermove', handlePointerMove);
      document.removeEventListener('focusin', handleFocusChange, true);
      document.removeEventListener('focusout', handleFocusChange, true);
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
      }
      clearCanvas();
    };
  }, [effectiveAnimationsEnabled]);

  return (
    <canvas
      ref={canvasRef}
      aria-hidden="true"
      className="pointer-events-none fixed inset-0 z-50"
    />
  );
}
