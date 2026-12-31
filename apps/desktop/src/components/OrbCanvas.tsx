import { useEffect, useRef } from "react";
import type { AlfredState } from "../lib/types";

export interface OrbCanvasProps {
  state: AlfredState;
  audioLevel: number;
  size?: number;
  className?: string;
}

interface StatePalette {
  coreInner: string;
  coreOuter: string;
  /** Lower-right rim color; defaults to coreInner. */
  rimEnd?: string;
  glow: string;
  ring: string;
}

const WAVE_STEPS = 32;

/** Draw the logo's glass rim, inner ring, waveform, and highlight over the core. */
function drawGlass(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  radius: number,
  palette: StatePalette,
  level: number,
  t: number,
): void {
  ctx.save();
  ctx.beginPath();
  ctx.arc(cx, cy, radius, 0, Math.PI * 2);
  ctx.clip();

  ctx.strokeStyle = "rgba(255, 255, 255, 0.28)";
  ctx.lineWidth = Math.max(0.75, radius * 0.04);
  ctx.beginPath();
  ctx.arc(cx, cy, radius * 0.42, 0, Math.PI * 2);
  ctx.stroke();

  const amplitude = radius * (0.16 + level * 0.4);
  ctx.strokeStyle = "rgba(255, 255, 255, 0.7)";
  ctx.lineWidth = Math.max(1, radius * 0.05);
  ctx.beginPath();
  for (let i = 0; i <= WAVE_STEPS; i += 1) {
    const u = (i / WAVE_STEPS) * 2 - 1;
    // Taper to zero at the rim, as in the logo.
    const y = Math.sin(u * Math.PI * 1.5 + t * 2) * amplitude * (1 - u * u);
    ctx.lineTo(cx + u * radius, cy + y);
  }
  ctx.stroke();

  const hx = cx - radius * 0.38;
  const hy = cy - radius * 0.45;
  const highlight = ctx.createRadialGradient(hx, hy, 0, hx, hy, radius * 0.55);
  highlight.addColorStop(0, "rgba(255, 255, 255, 0.55)");
  highlight.addColorStop(1, "rgba(255, 255, 255, 0)");
  ctx.fillStyle = highlight;
  ctx.fillRect(cx - radius, cy - radius, radius * 2, radius * 2);
  ctx.restore();

  const rim = ctx.createLinearGradient(cx - radius, cy - radius, cx + radius, cy + radius);
  rim.addColorStop(0.15, palette.coreInner);
  rim.addColorStop(0.85, palette.rimEnd ?? palette.coreInner);
  ctx.strokeStyle = rim;
  ctx.lineWidth = Math.max(1.25, radius * 0.08);
  ctx.beginPath();
  ctx.arc(cx, cy, radius, 0, Math.PI * 2);
  ctx.stroke();
}

const PALETTES: Record<AlfredState, StatePalette> = {
  // The logo's teal-to-violet glass; the other states keep their own signal colors.
  idle: {
    coreInner: "#5ee0e6",
    coreOuter: "#4338ca",
    rimEnd: "#d58cf5",
    glow: "rgba(96, 165, 250, 0.38)",
    ring: "rgba(203, 213, 225, 0.55)",
  },
  listening: {
    coreInner: "#5eead4",
    coreOuter: "#0d9488",
    glow: "rgba(45, 212, 191, 0.55)",
    ring: "rgba(94, 234, 212, 0.85)",
  },
  thinking: {
    coreInner: "#c4b5fd",
    coreOuter: "#6366f1",
    glow: "rgba(129, 140, 248, 0.5)",
    ring: "rgba(196, 181, 253, 0.8)",
  },
  speaking: {
    coreInner: "#6ee7b7",
    coreOuter: "#059669",
    glow: "rgba(16, 185, 129, 0.5)",
    ring: "rgba(110, 231, 183, 0.85)",
  },
  awaiting_confirmation: {
    coreInner: "#fde68a",
    coreOuter: "#d97706",
    glow: "rgba(245, 158, 11, 0.55)",
    ring: "rgba(253, 230, 138, 0.9)",
  },
  stopped: {
    coreInner: "#fca5a5",
    coreOuter: "#991b1b",
    glow: "rgba(239, 68, 68, 0.35)",
    ring: "rgba(252, 165, 165, 0.55)",
  },
  offline: {
    coreInner: "#94a3b8",
    coreOuter: "#334155",
    glow: "rgba(100, 116, 139, 0.28)",
    ring: "rgba(148, 163, 184, 0.4)",
  },
};

/** Audio-reactive HTML5 Canvas orb visualizing Alfred's live interaction state. */
export function OrbCanvas({
  state,
  audioLevel,
  size = 96,
  className = "",
}: OrbCanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const stateRef = useRef<AlfredState>(state);
  const targetAudioRef = useRef(audioLevel);
  const smoothedAudioRef = useRef(0);

  stateRef.current = state;
  targetAudioRef.current = Math.max(0, Math.min(1, audioLevel));

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) {
      return;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      return;
    }

    const dpr = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
    canvas.width = size * dpr;
    canvas.height = size * dpr;

    let rafId = 0;

    const draw = (nowMs: number) => {
      const t = nowMs / 1000;
      const currentState = stateRef.current;
      const palette = PALETTES[currentState] ?? PALETTES.idle;

      // Smooth 30fps audio level telemetry into 60fps visual motion.
      smoothedAudioRef.current +=
        (targetAudioRef.current - smoothedAudioRef.current) * 0.25;
      const level = smoothedAudioRef.current;

      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, size, size);

      const cx = size / 2;
      const cy = size / 2;
      const baseRadius = size * 0.25;

      const breathe =
        currentState === "offline" || currentState === "stopped"
          ? 0.02 * Math.sin(t * 1.4)
          : 0.06 * Math.sin(t * 2.4);
      const audioBoost =
        currentState === "listening" || currentState === "speaking"
          ? level * (size * 0.14)
          : level * (size * 0.05);
      const coreRadius = baseRadius * (1 + breathe) + audioBoost;

      // Outer ambient halo
      const haloRadius = coreRadius * 1.65;
      const halo = ctx.createRadialGradient(cx, cy, coreRadius * 0.4, cx, cy, haloRadius);
      halo.addColorStop(0, palette.glow);
      halo.addColorStop(1, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(cx, cy, haloRadius, 0, Math.PI * 2);
      ctx.fill();

      // Core orb gradient
      const coreGrad = ctx.createRadialGradient(
        cx - coreRadius * 0.28,
        cy - coreRadius * 0.28,
        coreRadius * 0.15,
        cx,
        cy,
        coreRadius,
      );
      coreGrad.addColorStop(0, palette.coreInner);
      coreGrad.addColorStop(1, palette.coreOuter);
      ctx.fillStyle = coreGrad;
      ctx.beginPath();
      ctx.arc(cx, cy, coreRadius, 0, Math.PI * 2);
      ctx.fill();

      const isStill = currentState === "offline" || currentState === "stopped";
      drawGlass(ctx, cx, cy, coreRadius, palette, level, isStill ? 0 : t);

      // State-specific outer ring / orbital motion
      ctx.strokeStyle = palette.ring;
      ctx.lineWidth = Math.max(1.5, size * 0.02);

      if (currentState === "thinking") {
        const orbitR = coreRadius + size * 0.08;
        const start = t * 3.2;
        ctx.beginPath();
        ctx.arc(cx, cy, orbitR, start, start + Math.PI * 1.15);
        ctx.stroke();

        ctx.beginPath();
        ctx.arc(cx, cy, orbitR + 4, -start * 0.7, -start * 0.7 + Math.PI * 0.7);
        ctx.stroke();
      } else if (currentState === "awaiting_confirmation") {
        const pulse = 0.5 + 0.5 * Math.sin(t * 6.0);
        ctx.globalAlpha = 0.45 + pulse * 0.55;
        ctx.beginPath();
        ctx.arc(cx, cy, coreRadius + 4 + pulse * 4, 0, Math.PI * 2);
        ctx.stroke();
      } else if (currentState === "listening" || currentState === "speaking") {
        const waveR = coreRadius + 5 + level * (size * 0.1);
        ctx.beginPath();
        ctx.arc(cx, cy, waveR, 0, Math.PI * 2);
        ctx.stroke();

        ctx.globalAlpha = 0.45;
        ctx.beginPath();
        ctx.arc(cx, cy, waveR + 5 + Math.sin(t * 5) * 2, 0, Math.PI * 2);
        ctx.stroke();
      } else {
        ctx.globalAlpha = 0.55;
        ctx.beginPath();
        ctx.arc(cx, cy, coreRadius + 4, 0, Math.PI * 2);
        ctx.stroke();
      }

      ctx.restore();
      rafId = requestAnimationFrame(draw);
    };

    rafId = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(rafId);
  }, [size]);

  return (
    <canvas
      ref={canvasRef}
      role="img"
      aria-label={`Alfred orb (${state})`}
      style={{ width: size, height: size }}
      className={className}
    />
  );
}
