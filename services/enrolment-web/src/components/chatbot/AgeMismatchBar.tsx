import { AlertTriangle, Calendar, GraduationCap } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import type { AgeGradeWarning } from '@/api/chatbot';

interface AgeMismatchBarProps {
  warning: AgeGradeWarning;
  isEditingGrade: boolean;
  onChangeDob: () => void;
  onChangeGrade: () => void;
  onCancelGradeEdit?: () => void;
  disabled: boolean;
}

export function AgeMismatchBar({
  warning,
  isEditingGrade,
  onChangeDob,
  onChangeGrade,
  onCancelGradeEdit,
  disabled,
}: AgeMismatchBarProps) {
  const minAge = warning.min_age ?? warning.min_age_years;
  const ageLabel =
    warning.age_label || `${warning.age_years}y ${warning.age_months}m`;

  return (
    <div className="mx-auto mb-2.5 max-w-3xl rounded-xl border border-amber-200/80 bg-amber-50/90 px-3.5 py-2.5 shadow-sm backdrop-blur-sm">
      <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex min-w-0 items-start gap-2.5">
          <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-amber-100 text-amber-700">
            <AlertTriangle className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <p className="text-xs font-semibold text-amber-900">
              Age &amp; grade mismatch
            </p>
            <p className="mt-0.5 text-[11px] leading-snug text-amber-800">
              With DOB <span className="font-semibold">{warning.dob}</span>, the child will be{' '}
              <span className="font-semibold">{ageLabel}</span> on {warning.cutoff_date}, below the
              usual minimum of <span className="font-semibold">{minAge} years</span> for{' '}
              <span className="font-semibold">{warning.grade}</span>.
            </p>
            {isEditingGrade && (
              <p className="mt-1 text-[11px] font-medium text-amber-900">
                Type the corrected grade below (e.g. Grade 8, Nursery, LKG).
              </p>
            )}
          </div>
        </div>

        <div className="flex w-full shrink-0 flex-col gap-2 sm:w-auto sm:flex-row sm:flex-wrap sm:items-center">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={onChangeDob}
            disabled={disabled}
            className="w-full border-amber-300 bg-white text-amber-900 hover:border-amber-400 hover:bg-amber-100/60 sm:w-auto"
          >
            <Calendar className="h-3.5 w-3.5" />
            Change date of birth
          </Button>
          {isEditingGrade ? (
            onCancelGradeEdit && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={onCancelGradeEdit}
                disabled={disabled}
                className="w-full sm:w-auto"
              >
                Cancel
              </Button>
            )
          ) : (
            <Button
              type="button"
              size="sm"
              onClick={onChangeGrade}
              disabled={disabled}
              className="w-full sm:w-auto"
            >
              <GraduationCap className="h-3.5 w-3.5" />
              Change grade
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
