import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';

const STORAGE_KEY = 'veda_nature_ambient';
const VIBE_STORAGE_KEY = 'veda_nature_vibe';

export type NatureVibe = 'morning' | 'golden' | 'night';

const VIBE_ORDER: readonly NatureVibe[] = ['morning', 'golden', 'night'];

interface NatureThemeContextValue {
  ambientEnabled: boolean;
  reducedMotion: boolean;
  effectiveAnimationsEnabled: boolean;
  vibe: NatureVibe;
  toggleAmbient: () => void;
  setAmbientEnabled: (enabled: boolean) => void;
  setVibe: (vibe: NatureVibe) => void;
  cycleVibe: () => void;
}

const DEFAULT_VALUE: NatureThemeContextValue = {
  ambientEnabled: true,
  reducedMotion: false,
  effectiveAnimationsEnabled: true,
  vibe: 'morning',
  toggleAmbient: () => {},
  setAmbientEnabled: () => {},
  setVibe: () => {},
  cycleVibe: () => {},
};

const NatureThemeContext = createContext<NatureThemeContextValue>(DEFAULT_VALUE);

function readStoredAmbient(): boolean {
  if (typeof window === 'undefined') return true;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw === 'false') return false;
    if (raw === 'true') return true;
  } catch {
    // Ignore storage access errors (private mode, sandboxed iframe, etc.)
  }
  return true;
}

function readStoredVibe(): NatureVibe {
  if (typeof window === 'undefined') return 'morning';
  try {
    const raw = window.localStorage.getItem(VIBE_STORAGE_KEY);
    if (raw === 'morning' || raw === 'golden' || raw === 'night') {
      return raw;
    }
  } catch {
    // Ignore storage access errors
  }
  return 'morning';
}

function readReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

export function NatureThemeProvider({ children }: { children: ReactNode }) {
  const [ambientEnabled, setAmbientState] = useState<boolean>(readStoredAmbient);
  const [reducedMotion, setReducedMotion] = useState<boolean>(readReducedMotion);
  const [vibe, setVibeState] = useState<NatureVibe>(readStoredVibe);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    const mq = window.matchMedia('(prefers-reduced-motion: reduce)');
    const handleChange = (event: MediaQueryListEvent) => {
      setReducedMotion(event.matches);
    };
    setReducedMotion(mq.matches);

    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', handleChange);
      return () => mq.removeEventListener('change', handleChange);
    }
    mq.addListener(handleChange);
    return () => mq.removeListener(handleChange);
  }, []);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    document.documentElement.dataset.natureVibe = vibe;
  }, [vibe]);

  const setAmbientEnabled = useCallback((enabled: boolean) => {
    setAmbientState(enabled);
    try {
      window.localStorage.setItem(STORAGE_KEY, String(enabled));
    } catch {
      // Ignore storage access errors
    }
  }, []);

  const toggleAmbient = useCallback(() => {
    setAmbientState((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(STORAGE_KEY, String(next));
      } catch {
        // Ignore storage access errors
      }
      return next;
    });
  }, []);

  const setVibe = useCallback((next: NatureVibe) => {
    setVibeState(next);
    try {
      window.localStorage.setItem(VIBE_STORAGE_KEY, next);
    } catch {
      // Ignore storage access errors
    }
  }, []);

  const cycleVibe = useCallback(() => {
    setVibeState((prev) => {
      const idx = VIBE_ORDER.indexOf(prev);
      const next = VIBE_ORDER[(idx + 1) % VIBE_ORDER.length];
      try {
        window.localStorage.setItem(VIBE_STORAGE_KEY, next);
      } catch {
        // Ignore storage access errors
      }
      return next;
    });
  }, []);

  const value = useMemo<NatureThemeContextValue>(() => {
    const effectiveAnimationsEnabled = ambientEnabled && !reducedMotion;
    return {
      ambientEnabled,
      reducedMotion,
      effectiveAnimationsEnabled,
      vibe,
      toggleAmbient,
      setAmbientEnabled,
      setVibe,
      cycleVibe,
    };
  }, [
    ambientEnabled,
    reducedMotion,
    vibe,
    toggleAmbient,
    setAmbientEnabled,
    setVibe,
    cycleVibe,
  ]);

  return (
    <NatureThemeContext.Provider value={value}>
      {children}
    </NatureThemeContext.Provider>
  );
}

export function useNatureTheme(): NatureThemeContextValue {
  return useContext(NatureThemeContext);
}
