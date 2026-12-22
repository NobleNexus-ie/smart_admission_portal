import { useEffect, useRef } from 'react';
import { useNatureTheme, type NatureVibe } from './NatureThemeContext';

type ParticleKind = 'leaf' | 'pollen' | 'sparkle' | 'butterfly';

interface TrailParticle {
  x: number;
  y: number;
  vx: number;
  vy: number;
  size: number;
  rotation: number;
  vr: number;
  wingPhase: number;
  life: number;
  maxLife: number;
  color: string;
  secondaryColor: string;
  kind: ParticleKind;
  glowing: boolean;
}

const VIBE_PALETTES: Record<NatureVibe, readonly string[]> = {
  morning: [
    '#F472B6', // blossom pink
    '#FBBF24', // dandelion gold
    '#34D399', // mint leaf
    '#38BDF8', // sky blue
    '#A78BFA', // lavender
    '#FB923C', // warm peach
  ],
  golden: [
    '#F59E0B', // honey gold
    '#FBBF24', // warm amber
    '#FB923C', // apricot
    '#FB7185', // coral rose
    '#84CC16', // sunlit sage
    '#FDE68A', // cream gold
  ],
  night: [
    '#FDE047', // warm firefly gold
    '#FBBF24', // amber glow
    '#C4B5FD', // starlight indigo
    '#5EEAD4', // moonlit mint
    '#BAE6FD', // soft ice
    '#F9A8D4', // twilight rose
  ],
};

const BASIC_KINDS: readonly ParticleKind[] = ['leaf', 'pollen', 'sparkle'];
const MAX_PARTICLES = 56;
const SPAWN_INTERVAL_MS = 28;
const BURST_COOLDOWN_MS = 90;
const MIN_SPAWN_DISTANCE_PX = 9;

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
    (active.matches(FOCUS_HEAVY_ACTIVE_SELECTOR) ||
      active.closest('[data-nature-quiet="true"]'))
  ) {
    return true;
  }
  if (target instanceof Element && target.closest(FOCUS_HEAVY_TARGET_SELECTOR)) {
    return true;
  }
  return false;
}

function drawLeaf(ctx: CanvasRenderingContext2D, size: number) {
  ctx.beginPath();
  ctx.moveTo(0, -size * 1.1);
  ctx.quadraticCurveTo(size * 0.95, -size * 0.2, 0, size * 1.05);
  ctx.quadraticCurveTo(-size * 0.95, -size * 0.2, 0, -size * 1.1);
  ctx.closePath();
  ctx.fill();

  ctx.save();
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.58)';
  ctx.lineWidth = Math.max(0.8, size * 0.14);
  ctx.lineCap = 'round';
  ctx.beginPath();
  ctx.moveTo(0, -size * 0.65);
  ctx.lineTo(0, size * 0.72);
  ctx.stroke();
  ctx.restore();
}

function drawFourPointSparkle(
  ctx: CanvasRenderingContext2D,
  size: number,
  twinkle: number,
) {
  const s = size * (0.85 + 0.25 * twinkle);
  const c = s * 0.16;
  ctx.beginPath();
  ctx.moveTo(0, -s);
  ctx.quadraticCurveTo(c, -c, s, 0);
  ctx.quadraticCurveTo(c, c, 0, s);
  ctx.quadraticCurveTo(-c, c, -s, 0);
  ctx.quadraticCurveTo(-c, -c, 0, -s);
  ctx.closePath();
  ctx.fill();
}

function drawPollen(
  ctx: CanvasRenderingContext2D,
  size: number,
  color: string,
  glowing: boolean,
) {
  const r = size * 0.52;
  if (glowing) {
    const glow = ctx.createRadialGradient(0, 0, r * 0.2, 0, 0, r * 2.4);
    glow.addColorStop(0, color);
    glow.addColorStop(0.45, color + '88');
    glow.addColorStop(1, color + '00');
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(0, 0, r * 2.4, 0, Math.PI * 2);
    ctx.fill();
  }
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.arc(0, 0, r, 0, Math.PI * 2);
  ctx.fill();
}

function drawMiniButterfly(
  ctx: CanvasRenderingContext2D,
  size: number,
  wingPhase: number,
  primary: string,
  secondary: string,
) {
  const wingSpan = 0.3 + 0.7 * Math.abs(Math.cos(wingPhase));
  ctx.save();
  ctx.scale(wingSpan, 1);

  ctx.fillStyle = primary;
  ctx.beginPath();
  ctx.ellipse(-size * 0.55, -size * 0.28, size * 0.58, size * 0.44, -0.35, 0, Math.PI * 2);
  ctx.ellipse(size * 0.55, -size * 0.28, size * 0.58, size * 0.44, 0.35, 0, Math.PI * 2);
  ctx.fill();

  ctx.fillStyle = secondary;
  ctx.beginPath();
  ctx.ellipse(-size * 0.42, size * 0.34, size * 0.4, size * 0.32, 0.3, 0, Math.PI * 2);
  ctx.ellipse(size * 0.42, size * 0.34, size * 0.4, size * 0.32, -0.3, 0, Math.PI * 2);
  ctx.fill();

  ctx.restore();

  ctx.fillStyle = 'rgba(71, 85, 105, 0.65)';
  ctx.beginPath();
  ctx.ellipse(0, 0, size * 0.12, size * 0.46, 0, 0, Math.PI * 2);
  ctx.fill();
}

export function NatureCursorTrail() {
  const { effectiveAnimationsEnabled, vibe } = useNatureTheme();
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const vibeRef = useRef<NatureVibe>(vibe);

  useEffect(() => {
    vibeRef.current = vibe;
  }, [vibe]);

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
    let lastBurstTime = 0;
    let lastSpawnX = -999;
    let lastSpawnY = -999;
    let prevPointerX = -999;
    let prevPointerY = -999;
    let prevPointerTime = 0;
    let colorIdx = 0;
    let kindIdx = 0;
    let spawnCount = 0;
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

    const pushParticle = (
      x: number,
      y: number,
      kind: ParticleKind,
      inheritVx: number,
      inheritVy: number,
      sizeBoost: number,
    ) => {
      if (particles.length >= MAX_PARTICLES) {
        particles.shift();
      }
      const palette = VIBE_PALETTES[vibeRef.current];
      const color = palette[colorIdx % palette.length];
      colorIdx += 1;
      const secondaryColor = palette[(colorIdx + 1) % palette.length];
      const isNight = vibeRef.current === 'night';

      const baseSize =
        kind === 'butterfly'
          ? 7.2 + Math.random() * 2.4
          : kind === 'pollen'
            ? 4.6 + Math.random() * 2.6
            : kind === 'sparkle'
              ? 5.8 + Math.random() * 3.2
              : 5.5 + Math.random() * 3.2;

      particles.push({
        x: x + (Math.random() - 0.5) * 10,
        y: y + (Math.random() - 0.5) * 10,
        vx: inheritVx + (Math.random() - 0.5) * (kind === 'butterfly' ? 1.2 : 0.85),
        vy:
          kind === 'butterfly'
            ? inheritVy - (0.45 + Math.random() * 0.55)
            : inheritVy + (kind === 'pollen' ? 0.1 + Math.random() * 0.35 : 0.25 + Math.random() * 0.55),
        size: baseSize * sizeBoost,
        rotation: kind === 'butterfly' ? (Math.random() - 0.5) * 0.5 : Math.random() * Math.PI * 2,
        vr: kind === 'butterfly' ? (Math.random() - 0.5) * 0.02 : (Math.random() - 0.5) * 0.09,
        wingPhase: Math.random() * Math.PI * 2,
        life: 0,
        maxLife:
          kind === 'butterfly'
            ? 880 + Math.random() * 320
            : 600 + Math.random() * 280,
        color,
        secondaryColor,
        kind,
        glowing: kind === 'pollen' && (isNight || Math.random() < 0.35),
      });
    };

    const step = (now: number) => {
      if (document.hidden) {
        rafId = null;
        lastFrameTime = 0;
        return;
      }

      const dt = lastFrameTime === 0 ? 16 : Math.min(now - lastFrameTime, 48);
      lastFrameTime = now;
      const scaleDt = dt / 16;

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
        const alpha =
          p.kind === 'butterfly'
            ? Math.min(1, progress * 5) * fade * 0.88
            : fade * fade * (p.glowing ? 0.88 : 0.78);
        const scale = p.kind === 'butterfly' ? 0.78 + Math.sin(progress * Math.PI) * 0.28 : 0.42 + fade * 0.62;

        // Gentle swirl drift & air drag
        p.vx *= Math.pow(0.96, scaleDt);
        p.vy *= Math.pow(p.kind === 'butterfly' ? 0.97 : 0.985, scaleDt);
        const swirl = Math.sin(progress * Math.PI * 2.5 + p.wingPhase) * (p.kind === 'butterfly' ? 0.65 : 0.28);
        p.x += (p.vx + swirl) * scaleDt;
        p.y += p.vy * scaleDt;
        p.rotation += p.vr * scaleDt;
        p.wingPhase += (p.kind === 'butterfly' ? 0.36 : 0.16) * scaleDt;

        ctx.save();
        ctx.globalAlpha = alpha;
        ctx.translate(p.x, p.y);
        ctx.rotate(p.rotation);
        ctx.scale(scale, scale);

        if (p.kind === 'leaf') {
          ctx.fillStyle = p.color;
          drawLeaf(ctx, p.size);
        } else if (p.kind === 'sparkle') {
          ctx.fillStyle = p.color;
          drawFourPointSparkle(ctx, p.size, Math.sin(p.wingPhase));
        } else if (p.kind === 'butterfly') {
          drawMiniButterfly(ctx, p.size, p.wingPhase, p.color, p.secondaryColor);
        } else {
          drawPollen(ctx, p.size, p.color, p.glowing);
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
      if (rafId === null && particles.length > 0 && !document.hidden) {
        lastFrameTime = 0;
        rafId = window.requestAnimationFrame(step);
      }
    };

    const handlePointerMove = (event: PointerEvent) => {
      if (event.pointerType !== 'mouse' || document.hidden) return;
      if (!spawningAllowed || isFocusHeavyState(event.target)) {
        prevPointerTime = 0;
        return;
      }

      const now = performance.now();
      let speed = 0;
      let moveVx = 0;
      let moveVy = 0;

      if (prevPointerTime > 0) {
        const dt = Math.max(now - prevPointerTime, 1);
        const rawDx = event.clientX - prevPointerX;
        const rawDy = event.clientY - prevPointerY;
        const dist = Math.hypot(rawDx, rawDy);
        speed = dist / dt; // px / ms
        moveVx = Math.max(-2.2, Math.min(2.2, (rawDx / dt) * 0.42));
        moveVy = Math.max(-2.2, Math.min(2.2, (rawDy / dt) * 0.42));
      }

      prevPointerX = event.clientX;
      prevPointerY = event.clientY;
      prevPointerTime = now;

      if (now - lastSpawnTime < SPAWN_INTERVAL_MS) return;

      const dx = event.clientX - lastSpawnX;
      const dy = event.clientY - lastSpawnY;
      if (dx * dx + dy * dy < MIN_SPAWN_DISTANCE_PX * MIN_SPAWN_DISTANCE_PX) {
        return;
      }

      lastSpawnTime = now;
      lastSpawnX = event.clientX;
      lastSpawnY = event.clientY;
      spawnCount += 1;

      if (speed >= 1.7 && now - lastBurstTime >= BURST_COOLDOWN_MS) {
        // Fast joyful flick -> 3-4 particle burst with guaranteed sparkle & likely butterfly
        lastBurstTime = now;
        pushParticle(event.clientX, event.clientY, 'sparkle', moveVx * 0.75, moveVy * 0.75, 1.18);
        pushParticle(event.clientX, event.clientY, 'leaf', moveVx * 0.55, moveVy * 0.55, 1.08);
        pushParticle(
          event.clientX,
          event.clientY,
          Math.random() < 0.75 ? 'butterfly' : 'pollen',
          moveVx * 0.35,
          moveVy * 0.35,
          1.12,
        );
        if (Math.random() < 0.6) {
          pushParticle(event.clientX, event.clientY, 'pollen', moveVx * 0.85, moveVy * 0.85, 1.05);
        }
      } else if (speed >= 0.75) {
        // Brisk move -> 2 particles inheriting subtle momentum
        const firstKind = BASIC_KINDS[kindIdx % BASIC_KINDS.length];
        kindIdx += 1;
        const secondKind: ParticleKind =
          Math.random() < 0.16 ? 'butterfly' : BASIC_KINDS[kindIdx % BASIC_KINDS.length];
        kindIdx += 1;
        pushParticle(event.clientX, event.clientY, firstKind, moveVx * 0.45, moveVy * 0.45, 1.04);
        pushParticle(event.clientX, event.clientY, secondKind, moveVx * 0.25, moveVy * 0.25, 0.96);
      } else {
        // Gentle move -> 1 delicate particle with occasional mini-butterfly
        const kind: ParticleKind =
          spawnCount % 12 === 0 ? 'butterfly' : BASIC_KINDS[kindIdx % BASIC_KINDS.length];
        kindIdx += 1;
        pushParticle(event.clientX, event.clientY, kind, moveVx * 0.2, moveVy * 0.2, 1);
      }

      ensureLoop();
    };

    const handleFocusChange = () => {
      spawningAllowed = !isFocusHeavyState();
    };

    const handleVisibilityChange = () => {
      if (document.hidden && rafId !== null) {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
    };

    window.addEventListener('resize', resize, { passive: true });
    window.addEventListener('pointermove', handlePointerMove, { passive: true });
    document.addEventListener('focusin', handleFocusChange, true);
    document.addEventListener('focusout', handleFocusChange, true);
    document.addEventListener('visibilitychange', handleVisibilityChange);

    return () => {
      window.removeEventListener('resize', resize);
      window.removeEventListener('pointermove', handlePointerMove);
      document.removeEventListener('focusin', handleFocusChange, true);
      document.removeEventListener('focusout', handleFocusChange, true);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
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
