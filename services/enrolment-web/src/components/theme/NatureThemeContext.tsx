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

interface NatureThemeContextValue {
  ambientEnabled: boolean;
  reducedMotion: boolean;
  effectiveAnimationsEnabled: boolean;
  toggleAmbient: () => void;
  setAmbientEnabled: (enabled: boolean) => void;
}

const DEFAULT_VALUE: NatureThemeContextValue = {
  ambientEnabled: true,
  reducedMotion: false,
  effectiveAnimationsEnabled: true,
  toggleAmbient: () => {},
  setAmbientEnabled: () => {},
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

function readReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

export function NatureThemeProvider({ children }: { children: ReactNode }) {
  const [ambientEnabled, setAmbientState] = useState<boolean>(readStoredAmbient);
  const [reducedMotion, setReducedMotion] = useState<boolean>(readReducedMotion);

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

  const value = useMemo<NatureThemeContextValue>(() => {
    const effectiveAnimationsEnabled = ambientEnabled && !reducedMotion;
    return {
      ambientEnabled,
      reducedMotion,
      effectiveAnimationsEnabled,
      toggleAmbient,
      setAmbientEnabled,
    };
  }, [ambientEnabled, reducedMotion, toggleAmbient, setAmbientEnabled]);

  return (
    <NatureThemeContext.Provider value={value}>
      {children}
    </NatureThemeContext.Provider>
  );
}

export function useNatureTheme(): NatureThemeContextValue {
  return useContext(NatureThemeContext);
}
