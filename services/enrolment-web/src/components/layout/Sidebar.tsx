import { useEffect, useRef, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { NavLink, useLocation } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { AnimatePresence, motion } from 'framer-motion';
import {
  LayoutDashboard,
  GraduationCap,
  User,
  Baby,
  ClipboardList,
  BarChart3,
  LogOut,
  School,
  Users,
  X,
  type LucideIcon,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { LanguageSelector } from '@/components/ui/LanguageSelector';
import { useNatureTheme } from '@/components/theme/NatureThemeContext';

export interface NavItem {
  to: string;
  label: string;
  i18nKey?: string;
  icon: LucideIcon;
  end?: boolean;
}

interface SidebarProps {
  items: NavItem[];
  brandSubtitle?: string;
  userLabel?: string;
  onLogout: () => void;
  mobileOpen?: boolean;
  onMobileClose?: () => void;
  drawerId?: string;
  triggerRef?: RefObject<HTMLButtonElement>;
}

const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export const PARENT_NAV: NavItem[] = [
  { to: '/dashboard', label: 'Dashboard', i18nKey: 'nav.dashboard', icon: LayoutDashboard, end: true },
  { to: '/enrolment', label: 'Enrolment', i18nKey: 'nav.enrolment', icon: GraduationCap, end: false },
  { to: '/profile/children', label: 'My Children', i18nKey: 'nav.children', icon: Baby, end: false },
  { to: '/profile', label: 'Profile', i18nKey: 'nav.profile', icon: User, end: true },
];

export const STAFF_NAV: NavItem[] = [
  {
    to: '/staff/applications',
    label: 'Applications',
    icon: ClipboardList,
    end: false,
  },
  {
    to: '/staff/analytics',
    label: 'Analytics',
    icon: BarChart3,
  },
];

export const STAFF_ADMIN_NAV: NavItem[] = [
  ...STAFF_NAV,
  {
    to: '/staff/settings',
    label: 'School Settings',
    icon: School,
  },
  {
    to: '/staff/members',
    label: 'Staff Members',
    icon: Users,
  },
];

function SidebarContent({
  items,
  brandSubtitle,
  userLabel,
  onLogout,
  onClose,
  closeButtonRef,
}: {
  items: NavItem[];
  brandSubtitle: string;
  userLabel?: string;
  onLogout: () => void;
  onClose?: () => void;
  closeButtonRef?: RefObject<HTMLButtonElement>;
}) {
  const { t } = useTranslation();

  return (
    <>
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-100/60 px-5 py-5 lg:py-6">
        <div className="flex min-w-0 items-center gap-3">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand-600 to-purple-500 shadow-glow">
            <GraduationCap className="h-5 w-5 text-white" />
          </div>
          <div className="min-w-0">
            <p className="truncate font-display text-sm font-bold gradient-text">
              VedaAcademy
            </p>
            <p className="truncate text-[11px] text-slate-400">{brandSubtitle}</p>
          </div>
        </div>
        {onClose && (
          <button
            ref={closeButtonRef}
            type="button"
            onClick={onClose}
            aria-label="Close navigation menu"
            className="inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-xl text-slate-500 transition hover:bg-slate-100 hover:text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-400 lg:hidden"
          >
            <X className="h-5 w-5" />
          </button>
        )}
      </div>

      <nav
        aria-label={`${brandSubtitle} links`}
        className="min-h-0 flex-1 space-y-1 overflow-y-auto overscroll-contain px-3 py-4"
      >
        {items.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            end={item.end}
            onClick={() => onClose?.()}
            className={({ isActive }) =>
              cn(
                'flex min-h-[44px] items-center gap-3 rounded-xl px-3 py-2 text-sm font-medium transition-all duration-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-400',
                isActive
                  ? 'bg-gradient-to-r from-brand-50 to-purple-50 text-brand-700 shadow-sm'
                  : 'text-slate-500 hover:bg-slate-50 hover:text-slate-800',
              )
            }
          >
            {({ isActive }) => (
              <>
                <span
                  className={cn(
                    'flex h-8 w-8 shrink-0 items-center justify-center rounded-lg transition-all',
                    isActive
                      ? 'bg-gradient-to-br from-brand-500 to-purple-500 text-white shadow-sm'
                      : 'bg-slate-100 text-slate-500',
                  )}
                >
                  <item.icon className="h-4 w-4" />
                </span>
                <span className="truncate">
                  {item.i18nKey ? t(item.i18nKey) : item.label}
                </span>
              </>
            )}
          </NavLink>
        ))}
      </nav>

      <div className="shrink-0 border-t border-slate-100/60 p-4">
        <div className="mb-2">
          <LanguageSelector />
        </div>
        {userLabel && (
          <p className="mb-2 truncate px-1 text-xs text-slate-400">{userLabel}</p>
        )}
        <button
          type="button"
          onClick={() => {
            onClose?.();
            onLogout();
          }}
          className="flex min-h-[44px] w-full items-center gap-3 rounded-xl px-3 py-2 text-sm font-medium text-slate-500 transition-all duration-200 hover:bg-red-50 hover:text-red-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-400"
        >
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-slate-100">
            <LogOut className="h-4 w-4" />
          </span>
          <span className="truncate">{t('nav.logout')}</span>
        </button>
      </div>
    </>
  );
}

export function Sidebar({
  items,
  brandSubtitle = 'Parent Portal',
  userLabel,
  onLogout,
  mobileOpen = false,
  onMobileClose,
  drawerId = 'sidebar-drawer',
  triggerRef,
}: SidebarProps) {
  const location = useLocation();
  const { reducedMotion } = useNatureTheme();
  const drawerRef = useRef<HTMLElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const prevPathRef = useRef(`${location.pathname}${location.search}`);
  const wasOpenRef = useRef(false);

  // Close drawer when the route changes
  useEffect(() => {
    const nextPath = `${location.pathname}${location.search}`;
    if (prevPathRef.current !== nextPath) {
      prevPathRef.current = nextPath;
      if (mobileOpen && onMobileClose) {
        onMobileClose();
      }
    }
  }, [location.pathname, location.search, mobileOpen, onMobileClose]);

  // Close drawer when viewport crosses into desktop (>=1024px)
  useEffect(() => {
    if (!mobileOpen || !onMobileClose) return;
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia('(min-width: 1024px)');
    const handleChange = (event: MediaQueryListEvent) => {
      if (event.matches) onMobileClose();
    };
    if (mq.matches) {
      onMobileClose();
      return;
    }
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', handleChange);
      return () => mq.removeEventListener('change', handleChange);
    }
    mq.addListener(handleChange);
    return () => mq.removeListener(handleChange);
  }, [mobileOpen, onMobileClose]);

  // Body scroll lock, Escape handler, and keyboard focus trap
  useEffect(() => {
    if (!mobileOpen) {
      if (wasOpenRef.current) {
        wasOpenRef.current = false;
        const trigger = triggerRef?.current;
        if (trigger && trigger.offsetParent !== null) {
          trigger.focus();
        }
      }
      return;
    }

    wasOpenRef.current = true;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';

    const focusRaf = window.requestAnimationFrame(() => {
      if (closeButtonRef.current) {
        closeButtonRef.current.focus();
      } else {
        const first = drawerRef.current?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR);
        first?.focus();
      }
    });

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onMobileClose?.();
        return;
      }

      if (e.key === 'Tab') {
        const drawer = drawerRef.current;
        if (!drawer) return;
        const focusables = Array.from(
          drawer.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
        ).filter((el) => el.offsetParent !== null && !el.hasAttribute('disabled'));

        if (focusables.length === 0) {
          e.preventDefault();
          return;
        }

        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement as HTMLElement | null;

        if (e.shiftKey) {
          if (!active || active === first || !drawer.contains(active)) {
            e.preventDefault();
            last.focus();
          }
        } else if (!active || active === last || !drawer.contains(active)) {
          e.preventDefault();
          first.focus();
        }
      }
    };

    document.addEventListener('keydown', handleKeyDown);
    return () => {
      window.cancelAnimationFrame(focusRaf);
      document.removeEventListener('keydown', handleKeyDown);
      document.body.style.overflow = prevOverflow;
    };
  }, [mobileOpen, onMobileClose, triggerRef]);

  const drawerTransition = reducedMotion
    ? { duration: 0 }
    : { type: 'spring' as const, damping: 32, stiffness: 320 };

  return (
    <>
      {/* Desktop persistent sidebar (>=1024px) */}
      <aside
        data-desktop-sidebar="true"
        className="hidden lg:flex lg:h-full lg:w-64 lg:shrink-0 lg:flex-col border-r border-slate-200/60 bg-white/70 backdrop-blur-lg overflow-hidden"
      >
        <SidebarContent
          items={items}
          brandSubtitle={brandSubtitle}
          userLabel={userLabel}
          onLogout={onLogout}
        />
      </aside>

      {/* Mobile / tablet off-canvas drawer (<1024px) */}
      {typeof document !== 'undefined' &&
        createPortal(
          <AnimatePresence>
            {mobileOpen && (
              <div className="lg:hidden">
                <motion.div
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                  exit={{ opacity: 0 }}
                  transition={reducedMotion ? { duration: 0 } : { duration: 0.2 }}
                  onClick={onMobileClose}
                  aria-hidden="true"
                  className="fixed inset-0 z-40 bg-slate-900/40 backdrop-blur-sm"
                />
                <motion.aside
                  ref={drawerRef}
                  id={drawerId}
                  role="dialog"
                  aria-modal="true"
                  aria-label={`${brandSubtitle} navigation`}
                  initial={{ x: '-100%' }}
                  animate={{ x: 0 }}
                  exit={{ x: '-100%' }}
                  transition={drawerTransition}
                  className="fixed inset-y-0 left-0 z-50 flex h-[100dvh] w-72 max-w-[calc(100vw-3rem)] flex-col overflow-hidden border-r border-slate-200/80 bg-white/95 pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)] shadow-2xl backdrop-blur-xl"
                >
                  <SidebarContent
                    items={items}
                    brandSubtitle={brandSubtitle}
                    userLabel={userLabel}
                    onLogout={onLogout}
                    onClose={onMobileClose}
                    closeButtonRef={closeButtonRef}
                  />
                </motion.aside>
              </div>
            )}
          </AnimatePresence>,
          document.body,
        )}
    </>
  );
}
