import { useCallback, useMemo, useRef, useState } from 'react';
import { Outlet, Navigate, useLocation } from 'react-router-dom';
import { Menu } from 'lucide-react';
import { Sidebar, STAFF_NAV, STAFF_ADMIN_NAV } from './Sidebar';
import { Breadcrumbs } from './Breadcrumbs';
import { NatureMotionToggle } from '@/components/theme/NatureMotionToggle';
import { useAuth } from '@/hooks/useAuth';
import { isAuthenticated } from '@/lib/auth';

const STAFF_DRAWER_ID = 'staff-sidebar-drawer';

export function StaffAuthGuard({ children }: { children: React.ReactNode }) {
  const location = useLocation();
  if (!isAuthenticated('staff')) {
    return <Navigate to="/staff/login" state={{ from: location }} replace />;
  }
  return <>{children}</>;
}

export function StaffLayout() {
  const { logout, staffUser } = useAuth();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const hamburgerRef = useRef<HTMLButtonElement>(null);

  const closeDrawer = useCallback(() => setDrawerOpen(false), []);

  const nav = useMemo(
    () => (staffUser?.role === 'school_admin' ? STAFF_ADMIN_NAV : STAFF_NAV),
    [staffUser?.role],
  );

  return (
    <div className="flex h-screen supports-[height:100dvh]:h-[100dvh] max-w-full overflow-hidden">
      <Sidebar
        items={nav}
        brandSubtitle="School Staff Portal"
        userLabel={staffUser?.name || staffUser?.email}
        onLogout={logout}
        mobileOpen={drawerOpen}
        onMobileClose={closeDrawer}
        drawerId={STAFF_DRAWER_ID}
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
              aria-controls={STAFF_DRAWER_ID}
              className="inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-xl text-slate-600 transition hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-400 lg:hidden"
            >
              <Menu className="h-5 w-5" />
            </button>
            <Breadcrumbs />
          </div>
          <div className="flex shrink-0 items-center gap-1.5 sm:gap-2">
            <NatureMotionToggle compact />
          </div>
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
          <Outlet />
        </div>
      </main>
    </div>
  );
}
