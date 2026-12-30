import { useCallback, useRef, useState } from 'react';
import { Outlet, Navigate, useLocation } from 'react-router-dom';
import { Menu } from 'lucide-react';
import { Sidebar, PARENT_NAV } from './Sidebar';
import { Breadcrumbs } from './Breadcrumbs';
import { useAuth } from '@/hooks/useAuth';
import { useProfile } from '@/hooks/useProfile';
import { PageLoader } from '@/components/ui/Spinner';
import { NotificationBell } from '@/components/ui/NotificationBell';
import { NatureMotionToggle } from '@/components/theme/NatureMotionToggle';
import { isAuthenticated } from '@/lib/auth';

const PARENT_DRAWER_ID = 'parent-sidebar-drawer';

export function ParentAuthGuard({ children }: { children: React.ReactNode }) {
  const location = useLocation();
  if (!isAuthenticated('parent')) {
    return <Navigate to="/login" state={{ from: location }} replace />;
  }
  return <>{children}</>;
}

export function ParentLayout() {
  const { logout, parentUser } = useAuth();
  const { profile, isLoading, isError, refetch, isComplete } = useProfile();
  const location = useLocation();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const hamburgerRef = useRef<HTMLButtonElement>(null);

  const closeDrawer = useCallback(() => setDrawerOpen(false), []);

  if (isLoading) {
    return (
      <div className="flex min-h-screen min-h-[100dvh] items-center justify-center">
        <PageLoader label="Loading your profile…" />
      </div>
    );
  }

  const allowedIncomplete = ['/profile', '/profile/children', '/profile/notifications', '/onboarding'];
  const isAllowedPage = allowedIncomplete.some((p) => location.pathname.startsWith(p));
  if (isError && !isAllowedPage) {
    return (
      <div className="flex min-h-screen min-h-[100dvh] items-center justify-center px-4">
        <div className="max-w-sm rounded-2xl border border-slate-200 bg-white p-6 text-center shadow-sm">
          <p className="text-sm font-medium text-slate-800">
            Could not verify your profile.
          </p>
          <button
            type="button"
            onClick={() => void refetch()}
            className="mt-4 inline-flex min-h-[44px] items-center justify-center rounded-xl bg-brand-600 px-5 py-2 text-sm font-medium text-white transition hover:bg-brand-700"
          >
            Retry
          </button>
        </div>
      </div>
    );
  }
  if (!isComplete && !isAllowedPage) {
    return <Navigate to="/onboarding" replace />;
  }

  const isChatbotRoute = location.pathname === '/enrolment/chatbot';

  return (
    <div className="flex h-screen supports-[height:100dvh]:h-[100dvh] max-w-full overflow-hidden">
      <Sidebar
        items={PARENT_NAV}
        brandSubtitle="Parent Portal"
        userLabel={profile?.full_name || parentUser?.email}
        onLogout={logout}
        mobileOpen={drawerOpen}
        onMobileClose={closeDrawer}
        drawerId={PARENT_DRAWER_ID}
        triggerRef={hamburgerRef}
      />
      <main className="min-w-0 flex-1 flex flex-col overflow-hidden">
        <header className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-100/60 bg-white/75 px-3 py-2 pt-[max(0.5rem,env(safe-area-inset-top))] backdrop-blur-sm sm:px-6">
          <div className="flex min-w-0 flex-1 items-center gap-1.5 sm:gap-2">
            <button
              ref={hamburgerRef}
              type="button"
              onClick={() => setDrawerOpen((v) => !v)}
              aria-label={drawerOpen ? 'Close navigation menu' : 'Open navigation menu'}
              aria-expanded={drawerOpen}
              aria-controls={PARENT_DRAWER_ID}
              className="inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-xl text-slate-600 transition hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-400 lg:hidden"
            >
              <Menu className="h-5 w-5" />
            </button>
            <Breadcrumbs />
          </div>
          <div className="flex shrink-0 items-center gap-1.5 sm:gap-2">
            {!isChatbotRoute && <NatureMotionToggle compact />}
            <NotificationBell />
          </div>
        </header>
        <div
          className={
            isChatbotRoute
              ? 'min-h-0 flex-1 flex flex-col overflow-y-auto overflow-x-hidden'
              : 'min-h-0 flex-1 overflow-y-auto overflow-x-hidden'
          }
        >
          <Outlet />
        </div>
      </main>
    </div>
  );
}
