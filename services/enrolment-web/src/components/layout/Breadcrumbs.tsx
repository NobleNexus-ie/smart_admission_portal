import { Fragment, useMemo } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ChevronRight } from 'lucide-react';

interface Crumb {
  label: string;
  to?: string;
}

export function Breadcrumbs() {
  const { pathname } = useLocation();
  const { t } = useTranslation();

  const crumbs = useMemo<Crumb[]>(() => {
    const clean = pathname.replace(/\/+$/, '') || '/';

    // Parent portal routes
    if (clean === '/dashboard') return [{ label: t('nav.dashboard') }];
    if (clean === '/onboarding') {
      return [{ label: t('nav.dashboard'), to: '/dashboard' }, { label: 'Onboarding' }];
    }
    if (clean === '/profile') return [{ label: t('nav.profile') }];
    if (clean === '/profile/children') {
      return [{ label: t('nav.profile'), to: '/profile' }, { label: t('nav.children') }];
    }
    if (clean === '/profile/notifications') {
      return [
        { label: t('nav.profile'), to: '/profile' },
        { label: t('profile.notifications') },
      ];
    }
    if (clean === '/enrolment') return [{ label: t('nav.enrolment') }];
    if (clean.startsWith('/enrolment/schools/')) {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('schools.viewDetails') },
      ];
    }
    if (clean === '/enrolment/compare') {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('schools.compare') },
      ];
    }
    if (clean.startsWith('/enrolment/apply/')) {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('application.title') },
      ];
    }
    if (clean === '/enrolment/applications') {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('applications.title') },
      ];
    }
    const respondMatch = /^\/enrolment\/applications\/([^/]+)\/respond-info$/.exec(clean);
    if (respondMatch) {
      const appId = respondMatch[1];
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('applications.title'), to: '/enrolment/applications' },
        { label: t('applications.viewDetails'), to: `/enrolment/applications/${appId}` },
        { label: 'Respond' },
      ];
    }
    if (clean.startsWith('/enrolment/applications/')) {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('applications.title'), to: '/enrolment/applications' },
        { label: t('applications.viewDetails') },
      ];
    }
    if (clean === '/enrolment/chatbot') {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('chatbot.title') },
      ];
    }
    if (clean === '/enrolment/chatbot/summary') {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('chatbot.title'), to: '/enrolment/chatbot' },
        { label: 'Summary' },
      ];
    }
    if (clean === '/enrolment/continue-from-chat') {
      return [
        { label: t('nav.enrolment'), to: '/enrolment' },
        { label: t('chatbot.title'), to: '/enrolment/chatbot' },
        { label: t('application.title') },
      ];
    }

    // Staff portal routes
    if (clean === '/staff/applications') return [{ label: t('staff.applications') }];
    if (clean.startsWith('/staff/applications/')) {
      return [
        { label: t('staff.applications'), to: '/staff/applications' },
        { label: t('staff.reviewApplication') },
      ];
    }
    if (clean === '/staff/analytics') return [{ label: t('staff.analytics') }];
    if (clean === '/staff/settings') return [{ label: 'School Settings' }];
    if (clean === '/staff/members') return [{ label: 'Staff Members' }];

    return [];
  }, [pathname, t]);

  if (crumbs.length === 0) return null;

  const shouldCollapseMiddle = crumbs.length > 2;

  return (
    <nav aria-label="Breadcrumb" className="min-w-0 flex-1">
      <ol className="flex min-w-0 items-center gap-1 text-xs sm:text-sm">
        {crumbs.map((crumb, idx) => {
          const isFirst = idx === 0;
          const isLast = idx === crumbs.length - 1;
          const isMiddle = shouldCollapseMiddle && !isFirst && !isLast;

          return (
            <Fragment key={`${crumb.label}-${idx}`}>
              {!isFirst && (
                <li
                  aria-hidden="true"
                  className={
                    isMiddle
                      ? 'hidden shrink-0 items-center text-slate-300 sm:flex'
                      : 'flex shrink-0 items-center text-slate-300'
                  }
                >
                  <ChevronRight className="h-3.5 w-3.5" />
                </li>
              )}
              {isMiddle && idx === 1 && (
                <>
                  <li
                    aria-hidden="true"
                    className="flex shrink-0 items-center text-slate-300 sm:hidden"
                  >
                    <ChevronRight className="h-3.5 w-3.5" />
                  </li>
                  <li
                    aria-hidden="true"
                    className="shrink-0 px-0.5 text-slate-400 sm:hidden"
                  >
                    …
                  </li>
                </>
              )}
              <li
                className={
                  isMiddle
                    ? 'hidden min-w-0 items-center sm:flex'
                    : isLast
                      ? 'flex min-w-0 flex-1 items-center sm:flex-none'
                      : 'flex min-w-0 shrink-0 items-center'
                }
              >
                {crumb.to && !isLast ? (
                  <Link
                    to={crumb.to}
                    className="inline-flex min-h-[36px] max-w-[110px] items-center truncate rounded-md px-1 font-medium text-slate-500 transition hover:bg-slate-100 hover:text-brand-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-400 sm:max-w-[180px]"
                  >
                    {crumb.label}
                  </Link>
                ) : (
                  <span
                    aria-current={isLast ? 'page' : undefined}
                    className="truncate px-1 font-semibold text-slate-800"
                  >
                    {crumb.label}
                  </span>
                )}
              </li>
            </Fragment>
          );
        })}
      </ol>
    </nav>
  );
}
