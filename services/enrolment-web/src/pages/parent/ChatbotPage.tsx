import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { motion } from 'framer-motion';
import {
  ArrowLeft,
  ArrowRight,
  Bot,
  CheckCircle2,
  FileText,
  Loader2,
  MessageSquare,
  Plus,
  Search,
  SendHorizontal,
  Trash2,
  User,
  UserCircle,
  School as SchoolIcon,
  Upload,
  PartyPopper,
} from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Dropdown } from '@/components/ui/Dropdown';
import { DocumentUpload } from '@/components/forms/DocumentUpload';
import {
  PhoneInputBar,
  type PhoneConfirmState,
} from '@/components/chatbot/PhoneInputBar';
import {
  DatePickerBar,
  isValidIsoDate,
} from '@/components/chatbot/DatePickerBar';
import { GenderPickerBar } from '@/components/chatbot/GenderPickerBar';
import { AgeMismatchBar } from '@/components/chatbot/AgeMismatchBar';
import { EnrollmentMascot } from '@/components/theme/EnrollmentMascot';
import { NatureMotionToggle } from '@/components/theme/NatureMotionToggle';
import {
  formatInternationalDisplay,
  normalizeNationalDigits,
  parsePastedInternational,
  resolveCountryFromNationality,
} from '@/lib/phoneCountries';
import { getErrorMessage } from '@/lib/utils';
import { SCHOOL_BOARDS } from '@/lib/types';
import { applicationsApi } from '@/api/applications';
import apiClient from '@/api/client';
import {
  chatbotApi,
  type AgeGradeWarning,
  type ChatbotResponse,
  type ChatMessage,
  type ChildOption,
  type PendingConfirmation,
  type RejectedCorrection,
  type SchoolFilters,
  type SchoolResult,
  type SessionListItem,
} from '@/api/chatbot';

const TOPIC_LABELS: Record<string, string> = {
  welcome: 'Getting started',
  student_details: 'Student details',
  academic_history: 'Academic history',
  additional_info: 'Additional info',
  review: 'Review',
  schools: 'School selection',
  documents: 'Documents & Submit',
};

const STATUS_STYLES: Record<string, { label: string; color: string }> = {
  active: { label: 'In progress', color: 'bg-blue-100 text-blue-700' },
  completed: { label: 'Ready to submit', color: 'bg-emerald-100 text-emerald-700' },
  switched_to_form: { label: 'Switched to form', color: 'bg-slate-100 text-slate-600' },
  abandoned: { label: 'Incomplete', color: 'bg-amber-100 text-amber-700' },
  submitted: { label: 'Submitted', color: 'bg-purple-100 text-purple-700' },
};

const FIELD_LABELS: Record<string, string> = {
  student_full_name: 'Full Name',
  date_of_birth: 'Date of Birth',
  gender: 'Gender',
  nationality: 'Nationality',
  grade_applying_for: 'Grade Applying For',
  previous_school_name: 'Previous School',
  previous_board: 'Previous Board',
  previous_marks: 'Previous Marks',
  emergency_contact_name: 'Emergency Contact',
  emergency_contact_phone: 'Emergency Phone',
  medical_conditions: 'Medical Conditions',
  special_needs: 'Special Needs',
};

const OPTIONAL_FIELDS = new Set([
  'nationality',
  'previous_school_name',
  'previous_board',
  'previous_marks',
  'medical_conditions',
  'special_needs',
]);

const NONE_ANSWER_FIELDS = new Set(['medical_conditions', 'special_needs']);

const EXTRA_DOC_LABELS: Record<string, string> = {
  transfer_certificate: 'Transfer Certificate',
  previous_marksheet: 'Previous Marksheet',
  migration_certificate: 'Migration Certificate',
  character_certificate: 'Character Certificate',
  caste_certificate: 'Caste Certificate',
  income_certificate: 'Income Certificate',
  address_proof: 'Address Proof',
};

function fieldToPicker(
  field: string | null | undefined,
): 'phone' | 'dob' | 'gender' | null {
  if (field === 'emergency_contact_phone') return 'phone';
  if (field === 'date_of_birth') return 'dob';
  if (field === 'gender') return 'gender';
  return null;
}

function buildPhoneConfirmFromPending(
  pc: PendingConfirmation,
  fallbackIso: string,
): PhoneConfirmState | null {
  if (pc.field !== 'emergency_contact_phone') return null;
  if (
    pc.reason !== 'phone_region_mismatch' &&
    pc.reason !== 'phone_country_differs_from_nationality'
  ) {
    return null;
  }
  const rawE164 = pc.e164 || pc.value;
  if (!rawE164) return null;
  const parsed = parsePastedInternational(rawE164);
  const countryIso = parsed?.country.iso || pc.phone_region || fallbackIso;
  const digits = parsed?.digits || rawE164.replace(/\D/g, '');
  const display = parsed
    ? formatInternationalDisplay(parsed.digits, parsed.country)
    : rawE164;
  const phonePart =
    pc.phone_region && pc.phone_country_code
      ? `${pc.phone_region} (${pc.phone_country_code})`
      : pc.phone_country_code || pc.phone_region || 'this number';
  const natPart = pc.nationality
    ? pc.nationality_country_code
      ? `${pc.nationality}, ${pc.nationality_country_code}`
      : pc.nationality
    : pc.nationality_region || 'the selected nationality';
  const mismatchReason = `${phonePart} differs from child's nationality (${natPart}). Click Confirm to keep it.`;
  return {
    e164: rawE164,
    display,
    countryIso,
    digits,
    needsBackendConfirm: true,
    mismatchReason,
  };
}

export function ChatbotPage() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const resumeId = params.get('session_id');

  const [view, setView] = useState<'list' | 'chat'>(resumeId ? 'chat' : 'list');
  const queryClient = useQueryClient();
  const sessionsQuery = useQuery({
    queryKey: ['chatbot', 'sessions'],
    queryFn: chatbotApi.listSessions,
    enabled: view === 'list' && !resumeId,
    staleTime: 60_000,
  });
  const sessions = sessionsQuery.data ?? [];
  const sessionsLoading = sessionsQuery.isLoading;
  const resumedIdRef = useRef<string | null>(null);
  const [sessionSearch, setSessionSearch] = useState('');
  const [selectMode, setSelectMode] = useState(false);
  const [selectedSessionIds, setSelectedSessionIds] = useState<Set<string>>(new Set());

  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [sessionId, setSessionId] = useState<string | null>(resumeId);
  const [currentTopic, setCurrentTopic] = useState('welcome');
  const [completeness, setCompleteness] = useState(0);
  const [appData, setAppData] = useState<Record<string, string>>({});
  const [rejectedCorrections, setRejectedCorrections] = useState<Record<string, RejectedCorrection>>({});
  const [sessionStatus, setSessionStatus] = useState<string>('active');
  const [children, setChildren] = useState<ChildOption[]>([]);
  const [missingMandatory, setMissingMandatory] = useState<string[]>([]);
  const [awaitingField, setAwaitingField] = useState<string | null>(null);
  const [editField, setEditField] = useState<string | null>(null);
  const [ageGradeWarning, setAgeGradeWarning] = useState<AgeGradeWarning | null>(null);
  const [isGradeEditing, setIsGradeEditing] = useState(false);
  const [selectedSchoolIds, setSelectedSchoolIds] = useState<Set<string>>(new Set());
  const [alreadySubmittedSchoolIds, setAlreadySubmittedSchoolIds] = useState<Set<string>>(new Set());
  const [input, setInput] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showChildPicker, setShowChildPicker] = useState(false);
  const [awaitingChildSelection, setAwaitingChildSelection] = useState(false);
  const [noSavedChildren, setNoSavedChildren] = useState(false);
  const [isNewChildFlow, setIsNewChildFlow] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const [phoneCountryIso, setPhoneCountryIso] = useState('IN');
  const [phoneCountryTouched, setPhoneCountryTouched] = useState(false);
  const [phoneDigits, setPhoneDigits] = useState('');
  const [phoneConfirm, setPhoneConfirm] = useState<PhoneConfirmState | null>(null);
  const [isPhoneEditing, setIsPhoneEditing] = useState(false);
  const [phoneErrorHint, setPhoneErrorHint] = useState<string | null>(null);
  const [dobValue, setDobValue] = useState('');
  const [lastSelectedDob, setLastSelectedDob] = useState('');
  const [isDobEditing, setIsDobEditing] = useState(false);
  const [dobErrorHint, setDobErrorHint] = useState<string | null>(null);
  const [isGenderEditing, setIsGenderEditing] = useState(false);
  const [isGenderManualMode, setIsGenderManualMode] = useState(false);
  const [genderErrorHint, setGenderErrorHint] = useState<string | null>(null);
  const [useManualTextFallback, setUseManualTextFallback] = useState(false);
  const bottomRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const phoneInputRef = useRef<HTMLInputElement>(null);
  const prevAppDataRef = useRef<Record<string, string>>({});
  const prevRejectedRef = useRef<Record<string, RejectedCorrection>>({});
  const lastSelectedDobRef = useRef('');
  const [viewportStyle, setViewportStyle] = useState<{ maxHeight?: string }>({});

  // School selection state
  const [schools, setSchools] = useState<SchoolResult[]>([]);
  const [schoolsLoading, setSchoolsLoading] = useState(false);
  const [schoolSearch, setSchoolSearch] = useState('');
  const [schoolFilterBoard, setSchoolFilterBoard] = useState('');
  const [schoolFilterCity, setSchoolFilterCity] = useState('');
  const schoolReqIdRef = useRef(0);
  const filterTimerRef = useRef<number | undefined>(undefined);

  // Document upload state
  const [birthCert, setBirthCert] = useState<File | null>(null);
  const [photo, setPhoto] = useState<File | null>(null);
  const [transcripts, setTranscripts] = useState<File | null>(null);
  const [extraDocs, setExtraDocs] = useState<Record<string, File | null>>({});
  const [docError, setDocError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (resumeId && resumedIdRef.current !== resumeId) {
      resumedIdRef.current = resumeId;
      resumeChat(resumeId);
    }
    return () => {
      if (filterTimerRef.current !== undefined) {
        window.clearTimeout(filterTimerRef.current);
      }
    };
  }, [resumeId]);

  useEffect(() => {
    if (sessionsQuery.error) {
      setError(getErrorMessage(sessionsQuery.error));
    }
  }, [sessionsQuery.error]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, isLoading, currentTopic]);

  // Track visualViewport so the chat composer stays above mobile virtual keyboards
  useEffect(() => {
    if (view !== 'chat' || typeof window === 'undefined' || !window.visualViewport) {
      setViewportStyle({});
      return;
    }
    const vv = window.visualViewport;
    const updateViewport = () => {
      const keyboardOpen = vv.height < window.innerHeight - 100;
      if (keyboardOpen) {
        setViewportStyle({ maxHeight: `${Math.max(220, Math.round(vv.height - 56))}px` });
        window.requestAnimationFrame(() => {
          bottomRef.current?.scrollIntoView({ block: 'end' });
        });
      } else {
        setViewportStyle({});
      }
    };
    updateViewport();
    vv.addEventListener('resize', updateViewport);
    vv.addEventListener('scroll', updateViewport);
    return () => {
      vv.removeEventListener('resize', updateViewport);
      vv.removeEventListener('scroll', updateViewport);
    };
  }, [view]);

  const hasPendingAgeMismatch = ageGradeWarning?.status === 'pending';
  const backendPicker = fieldToPicker(editField) ?? fieldToPicker(awaitingField);
  const isReview =
    currentTopic === 'review' &&
    missingMandatory.length === 0 &&
    !isEditing &&
    backendPicker === null &&
    !hasPendingAgeMismatch &&
    !isGradeEditing &&
    !isDobEditing &&
    !isGenderEditing &&
    !isPhoneEditing &&
    phoneConfirm === null;
  const isSchools = currentTopic === 'schools';
  const isDocuments = currentTopic === 'documents';
  const isSubmitted = sessionStatus === 'submitted';
  const hideTextInput = isReview || isDocuments || isSubmitted;
  const hasSelectedChild = Boolean(
    appData.student_full_name ||
      appData.date_of_birth ||
      appData.gender ||
      appData.grade_applying_for,
  );
  const isChildSelectionCardActive =
    !isSubmitted &&
    !isNewChildFlow &&
    !hasSelectedChild &&
    children.length > 0 &&
    (showChildPicker || awaitingChildSelection);
  const isChildSelectionPending =
    isChildSelectionCardActive ||
    (!isSubmitted && awaitingChildSelection && !isNewChildFlow && !hasSelectedChild);
  const hasAnyChildDetails =
    hasSelectedChild || Object.values(appData).some((val) => Boolean(val));
  const showNoSavedChildrenCue =
    !isSubmitted &&
    !isLoading &&
    messages.length > 0 &&
    noSavedChildren &&
    !isChildSelectionCardActive &&
    !hasAnyChildDetails;
  const passivePhoneFallback =
    !hideTextInput &&
    !isChildSelectionPending &&
    !isEditing &&
    currentTopic === 'additional_info' &&
    Boolean(appData.emergency_contact_name) &&
    !appData.emergency_contact_phone;
  const awaitingPhone =
    !hideTextInput &&
    !isChildSelectionPending &&
    (awaitingField === 'emergency_contact_phone' || passivePhoneFallback);
  const activePicker: 'phone' | 'dob' | 'gender' | null =
    hideTextInput || isSubmitted || isChildSelectionPending
      ? null
      : phoneConfirm !== null || isPhoneEditing
        ? 'phone'
        : isDobEditing
          ? 'dob'
          : isGenderEditing
            ? 'gender'
            : backendPicker !== null
              ? backendPicker
              : passivePhoneFallback
                ? 'phone'
                : null;
  const pickerLocksTextInput =
    activePicker !== null && (isGenderManualMode || !useManualTextFallback);

  useEffect(() => {
    setUseManualTextFallback(false);
    if (activePicker !== 'gender') {
      setIsGenderManualMode(false);
    }
  }, [activePicker]);

  useEffect(() => {
    if (activePicker === 'dob' && !dobValue) {
      const prefill = lastSelectedDob || appData.date_of_birth || '';
      if (prefill) {
        setDobValue(prefill);
      }
    }
  }, [activePicker, dobValue, lastSelectedDob, appData.date_of_birth]);

  useEffect(() => {
    if (awaitingPhone && !phoneCountryTouched && !isPhoneEditing) {
      setPhoneCountryIso(resolveCountryFromNationality(appData.nationality).iso);
    }
  }, [awaitingPhone, phoneCountryTouched, isPhoneEditing, appData.nationality]);

  useEffect(() => {
    if (!isSending && !hideTextInput && !pickerLocksTextInput) {
      setTimeout(() => inputRef.current?.focus(), 50);
    }
  }, [isSending, hideTextInput, pickerLocksTextInput, messages]);

  function prefillPhoneFromSaved(rawPhone: string, nationality?: string) {
    const parsed = parsePastedInternational(rawPhone);
    if (parsed) {
      setPhoneCountryIso(parsed.country.iso);
      setPhoneCountryTouched(true);
      setPhoneDigits(parsed.digits);
      return;
    }
    const fallbackCountry = resolveCountryFromNationality(nationality);
    setPhoneCountryIso(fallbackCountry.iso);
    setPhoneCountryTouched(false);
    setPhoneDigits(normalizeNationalDigits(rawPhone, fallbackCountry));
  }

  function resetPickerStates() {
    setEditField(null);
    setIsGradeEditing(false);
    setPhoneCountryIso('IN');
    setPhoneCountryTouched(false);
    setPhoneDigits('');
    setPhoneConfirm(null);
    setIsPhoneEditing(false);
    setPhoneErrorHint(null);
    setDobValue('');
    setLastSelectedDob('');
    lastSelectedDobRef.current = '';
    setIsDobEditing(false);
    setDobErrorHint(null);
    setIsGenderEditing(false);
    setIsGenderManualMode(false);
    setGenderErrorHint(null);
    setUseManualTextFallback(false);
  }

  function resetChatState() {
    if (filterTimerRef.current !== undefined) {
      window.clearTimeout(filterTimerRef.current);
      filterTimerRef.current = undefined;
    }
    schoolReqIdRef.current += 1;
    prevAppDataRef.current = {};
    prevRejectedRef.current = {};
    setMessages([]);
    setSessionId(null);
    setCurrentTopic('welcome');
    setCompleteness(0);
    setAppData({});
    setRejectedCorrections({});
    setSessionStatus('active');
    setChildren([]);
    setMissingMandatory([]);
    setAwaitingField(null);
    setAgeGradeWarning(null);
    setSelectedSchoolIds(new Set());
    setAlreadySubmittedSchoolIds(new Set());
    setInput('');
    setShowChildPicker(false);
    setAwaitingChildSelection(false);
    setNoSavedChildren(false);
    setIsNewChildFlow(false);
    setIsEditing(false);
    resetPickerStates();
    setError(null);
    setSchools([]);
    setSchoolSearch('');
    setSchoolFilterBoard('');
    setSchoolFilterCity('');
    setBirthCert(null);
    setPhoto(null);
    setTranscripts(null);
    setExtraDocs({});
    setDocError(null);
  }

  async function resumeChat(id: string) {
    resetChatState();
    setView('chat');
    setIsLoading(true);
    try {
      const res = await chatbotApi.resume(id);
      applyResponse(res);
      const hasStudentProgress = Boolean(
        res.application_data.student_full_name ||
          res.application_data.date_of_birth ||
          res.application_data.gender ||
          res.application_data.grade_applying_for,
      );
      setShowChildPicker(
        res.awaiting_child_selection !== undefined
          ? Boolean(res.awaiting_child_selection)
          : Boolean(
              !res.skip_child_match &&
                !hasStudentProgress &&
                res.children &&
                res.children.length > 0 &&
                res.status === 'active',
            ),
      );
      if ((res.current_topic === 'schools' || res.current_topic === 'documents') && res.schools === undefined) {
        await loadSchools(id);
      }
    } catch (e) {
      setError(getErrorMessage(e));
      setView('list');
      queryClient.invalidateQueries({ queryKey: ['chatbot', 'sessions'] });
    } finally {
      setIsLoading(false);
    }
  }

  async function startNewChat() {
    resetChatState();
    setView('chat');
    setIsLoading(true);
    try {
      const res = await chatbotApi.start();
      applyResponse(res);
      queryClient.invalidateQueries({ queryKey: ['chatbot', 'sessions'] });
      const hasStudentProgress = Boolean(
        res.application_data.student_full_name ||
          res.application_data.date_of_birth ||
          res.application_data.gender ||
          res.application_data.grade_applying_for,
      );
      setShowChildPicker(
        res.awaiting_child_selection !== undefined
          ? Boolean(res.awaiting_child_selection)
          : Boolean(
              !res.skip_child_match &&
                !hasStudentProgress &&
                res.children &&
                res.children.length > 0,
            ),
      );
    } catch (e) {
      setError(getErrorMessage(e));
    } finally {
      setIsLoading(false);
    }
  }

  function applySchoolState(filters?: SchoolFilters, list?: SchoolResult[]) {
    if (filters !== undefined) {
      setSchoolFilterBoard(filters.board || '');
      setSchoolFilterCity(filters.city || '');
      setSchoolSearch(filters.name || '');
    }
    if (list !== undefined) {
      setSchools(list);
    }
  }

  function applyResponse(
    res: ChatbotResponse,
    options?: {
      submittedPhone?: { e164: string; countryIso: string; digits: string };
    },
  ) {
    const prevApp = prevAppDataRef.current;
    const prevRejected = prevRejectedRef.current;
    const nextRejected = res.rejected_corrections || {};

    setSessionId(res.session_id);
    setMessages(res.conversation_history);
    setCurrentTopic(res.current_topic);
    setCompleteness(res.completeness);
    setAppData(res.application_data);
    setRejectedCorrections(nextRejected);
    setSessionStatus(res.status);
    const nextChildren = res.children || [];
    const nextSkipChildMatch = Boolean(res.skip_child_match);
    const hasStudentProgress = Boolean(
      res.application_data.student_full_name ||
        res.application_data.date_of_birth ||
        res.application_data.gender ||
        res.application_data.grade_applying_for,
    );
    const nextAwaitingChildSelection =
      res.awaiting_child_selection !== undefined
        ? Boolean(res.awaiting_child_selection)
        : !nextSkipChildMatch &&
          nextChildren.length > 0 &&
          !hasStudentProgress &&
          (res.current_topic === 'welcome' || res.current_topic === 'student_details') &&
          res.status === 'active';
    const nextNoSavedChildren =
      res.no_saved_children !== undefined
        ? Boolean(res.no_saved_children)
        : Boolean(
            res.saved_children_count === 0 &&
              !nextSkipChildMatch &&
              !hasStudentProgress &&
              !res.pending_confirmation &&
              (res.current_topic === 'welcome' || res.current_topic === 'student_details') &&
              res.status === 'active',
          );
    setChildren(nextChildren);
    setIsNewChildFlow(nextSkipChildMatch);
    setAwaitingChildSelection(nextAwaitingChildSelection);
    setNoSavedChildren(nextNoSavedChildren);
    setShowChildPicker(nextAwaitingChildSelection);
    if (nextAwaitingChildSelection) {
      setIsDobEditing(false);
      setIsGenderEditing(false);
      setIsGenderManualMode(false);
      setIsPhoneEditing(false);
      setPhoneConfirm(null);
    }
    setMissingMandatory(res.missing_mandatory || []);
    setAwaitingField(nextAwaitingChildSelection ? null : (res.awaiting_field ?? null));
    setEditField(nextAwaitingChildSelection ? null : (res.edit_field ?? null));
    setAgeGradeWarning(res.age_grade_warning ?? null);

    if (!nextAwaitingChildSelection) {
      // Phone confirmation sync
      const pendingPhone = res.pending_confirmation
        ? buildPhoneConfirmFromPending(
            res.pending_confirmation,
            resolveCountryFromNationality(res.application_data.nationality).iso,
          )
        : null;
      const savedPhone = res.application_data.emergency_contact_phone || '';
      const phoneEditRequested =
        res.edit_field === 'emergency_contact_phone' ||
        res.awaiting_field === 'emergency_contact_phone';
      if (pendingPhone) {
        setPhoneConfirm(pendingPhone);
        setPhoneCountryIso(pendingPhone.countryIso);
        setPhoneCountryTouched(true);
        setPhoneDigits(pendingPhone.digits);
        setIsPhoneEditing(false);
      } else if (
        options?.submittedPhone &&
        savedPhone !== options.submittedPhone.e164
      ) {
        setPhoneCountryIso(options.submittedPhone.countryIso);
        setPhoneCountryTouched(true);
        setPhoneDigits(options.submittedPhone.digits);
      } else if (phoneEditRequested && savedPhone) {
        setPhoneConfirm(null);
        setPhoneErrorHint(null);
        prefillPhoneFromSaved(savedPhone, res.application_data.nationality);
      } else if (savedPhone) {
        setPhoneConfirm((prev) => (prev?.needsBackendConfirm ? null : prev));
        setIsPhoneEditing(false);
        setPhoneErrorHint(null);
        setUseManualTextFallback(false);
      }

      // DOB sync
      const nextDob = res.application_data.date_of_birth || '';
      const prevDob = prevApp.date_of_birth || '';
      const nextDobRejected = nextRejected.date_of_birth;
      const prevDobRejected = prevRejected.date_of_birth;
      const dobRejectionChanged =
        Boolean(nextDobRejected) &&
        (!prevDobRejected ||
          prevDobRejected.attempted_value !== nextDobRejected.attempted_value ||
          prevDobRejected.reason !== nextDobRejected.reason);

      if (nextDob && nextDob !== prevDob) {
        setLastSelectedDob(nextDob);
        lastSelectedDobRef.current = nextDob;
        setDobValue(nextDob);
        setIsDobEditing(false);
        setDobErrorHint(null);
      } else if (
        res.pending_confirmation?.field === 'date_of_birth' &&
        isValidIsoDate(res.pending_confirmation.value)
      ) {
        setDobValue(res.pending_confirmation.value);
      } else if (dobRejectionChanged) {
        setIsDobEditing(true);
        setDobValue((prev) => prev || lastSelectedDobRef.current || nextDob || '');
        setDobErrorHint('That date was not accepted. Please pick a valid date of birth.');
      } else if (res.edit_field === 'date_of_birth') {
        const prefill = nextDob || lastSelectedDobRef.current || '';
        if (prefill) {
          setDobValue(prefill);
        }
      } else if (res.awaiting_field === 'date_of_birth') {
        const prefill = lastSelectedDobRef.current || nextDob;
        if (prefill) {
          setDobValue(prefill);
        }
      }

      // Gender sync
      const nextGender = res.application_data.gender || '';
      const prevGender = prevApp.gender || '';
      const nextGenderRejected = nextRejected.gender;
      const prevGenderRejected = prevRejected.gender;
      const genderRejectionChanged =
        Boolean(nextGenderRejected) &&
        (!prevGenderRejected ||
          prevGenderRejected.attempted_value !== nextGenderRejected.attempted_value ||
          prevGenderRejected.reason !== nextGenderRejected.reason);

      if (nextGender && nextGender !== prevGender) {
        setIsGenderEditing(false);
        setIsGenderManualMode(false);
        setGenderErrorHint(null);
      } else if (genderRejectionChanged) {
        setIsGenderEditing(true);
        setGenderErrorHint('Please choose a valid gender option or enter a custom label under Other.');
      }
    }

    prevAppDataRef.current = res.application_data;
    prevRejectedRef.current = nextRejected;

    setSelectedSchoolIds(new Set(res.selected_school_ids || []));
    setAlreadySubmittedSchoolIds(new Set(res.already_submitted_school_ids || []));
    if (res.school_filters !== undefined || res.schools !== undefined) {
      if (filterTimerRef.current !== undefined) {
        window.clearTimeout(filterTimerRef.current);
        filterTimerRef.current = undefined;
      }
      schoolReqIdRef.current += 1;
      applySchoolState(res.school_filters, res.schools);
    }
  }

  async function loadSchools(
    sid: string,
    filters?: { board?: string; city?: string; area?: string; name?: string },
  ) {
    const reqId = ++schoolReqIdRef.current;
    setSchoolsLoading(true);
    try {
      const res = await chatbotApi.searchSchools(sid, filters);
      if (reqId !== schoolReqIdRef.current) return;
      applySchoolState(res.school_filters, res.schools);
    } catch {
      // non-critical
    } finally {
      if (reqId === schoolReqIdRef.current) {
        setSchoolsLoading(false);
      }
    }
  }

  function scheduleManualSchoolSearch(next: { board: string; city: string; name: string }, immediate = false) {
    if (!sessionId) return;
    if (filterTimerRef.current !== undefined) {
      window.clearTimeout(filterTimerRef.current);
      filterTimerRef.current = undefined;
    }
    if (immediate) {
      void loadSchools(sessionId, next);
      return;
    }
    filterTimerRef.current = window.setTimeout(() => {
      filterTimerRef.current = undefined;
      void loadSchools(sessionId, next);
    }, 250);
  }

  async function handleSelectChild(child: ChildOption) {
    if (!sessionId) return;
    setShowChildPicker(false);
    setAwaitingChildSelection(false);
    resetPickerStates();
    setIsSending(true);
    setError(null);
    try {
      const res = await chatbotApi.selectChild(sessionId, child.id);
      applyResponse(res);
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  async function handleNewChildInstead() {
    if (!sessionId) return;
    setIsNewChildFlow(true);
    setShowChildPicker(false);
    setAwaitingChildSelection(false);
    setIsEditing(false);
    resetPickerStates();
    setDocError(null);
    setSelectedSchoolIds(new Set());
    setAlreadySubmittedSchoolIds(new Set());
    setBirthCert(null);
    setPhoto(null);
    setTranscripts(null);
    setExtraDocs({});
    setIsSending(true);
    setError(null);
    try {
      const res = await chatbotApi.respond(sessionId, '__new_child__');
      applyResponse(res);
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  function handleAgeMismatchChangeDob() {
    setIsGradeEditing(false);
    const prefill =
      ageGradeWarning?.dob ||
      appData.date_of_birth ||
      lastSelectedDobRef.current ||
      '';
    if (prefill) {
      setDobValue(prefill);
    }
    setDobErrorHint(null);
    setUseManualTextFallback(false);
    setIsDobEditing(true);
  }

  function handleAgeMismatchChangeGrade() {
    setIsDobEditing(false);
    setIsGradeEditing(true);
    setUseManualTextFallback(false);
    setTimeout(() => inputRef.current?.focus(), 0);
  }

  async function sendMessage(e: React.FormEvent) {
    e.preventDefault();
    const text = input.trim();
    if (!text || !sessionId || isSending) return;

    const lower = text.toLowerCase();
    const hasEditVerb =
      lower.startsWith('update ') ||
      lower.startsWith('change ') ||
      lower.startsWith('set ') ||
      lower.startsWith('correct ');
    const payload =
      isGradeEditing && !hasEditVerb
        ? `Update grade applying for to ${text}`
        : text;

    setInput('');
    setMessages((prev) => [...prev, { role: 'user', content: payload }]);
    setIsSending(true);
    setError(null);

    try {
      const res = await chatbotApi.respond(sessionId, payload);
      applyResponse(res);
      if (
        isGradeEditing &&
        (res.application_data.grade_applying_for !== appData.grade_applying_for ||
          res.age_grade_warning?.status !== 'pending')
      ) {
        setIsGradeEditing(false);
      }
      if (
        isEditing &&
        !res.awaiting_field &&
        !res.edit_field &&
        !res.pending_confirmation
      ) {
        setIsEditing(false);
      }
      if (
        res.application_data.emergency_contact_phone &&
        res.pending_confirmation?.field !== 'emergency_contact_phone' &&
        res.edit_field !== 'emergency_contact_phone' &&
        res.awaiting_field !== 'emergency_contact_phone'
      ) {
        setPhoneConfirm(null);
        setIsPhoneEditing(false);
        setPhoneErrorHint(null);
      }
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
      inputRef.current?.focus();
    }
  }

  async function handleDobSend(isoDate: string) {
    if (!sessionId || isSending) return;
    const payload = appData.date_of_birth
      ? `Update date of birth to ${isoDate}`
      : isoDate;

    setLastSelectedDob(isoDate);
    lastSelectedDobRef.current = isoDate;
    setDobValue(isoDate);
    setMessages((prev) => [...prev, { role: 'user', content: payload }]);
    setIsSending(true);
    setError(null);
    setDobErrorHint(null);

    try {
      const res = await chatbotApi.respond(sessionId, payload);
      applyResponse(res);
      if (res.application_data.date_of_birth === isoDate) {
        setIsDobEditing(false);
        setEditField((prev) => (prev === 'date_of_birth' ? null : prev));
        setDobErrorHint(null);
        setUseManualTextFallback(false);
        if (
          isEditing &&
          !res.awaiting_field &&
          !res.edit_field &&
          !res.pending_confirmation
        ) {
          setIsEditing(false);
        }
      } else {
        setIsDobEditing(true);
        setDobValue(isoDate);
        setDobErrorHint('That date was not accepted. Please pick a valid date of birth.');
      }
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  async function handleGenderSelect(selected: string) {
    if (!sessionId || isSending) return;
    const payload = appData.gender
      ? `Update gender to ${selected}`
      : selected;

    setMessages((prev) => [...prev, { role: 'user', content: payload }]);
    setIsSending(true);
    setError(null);
    setGenderErrorHint(null);

    try {
      const res = await chatbotApi.respond(sessionId, payload);
      applyResponse(res);
      const nextGender = res.application_data.gender || '';
      const wasAccepted =
        Boolean(nextGender) &&
        !res.rejected_corrections?.gender &&
        res.awaiting_field !== 'gender' &&
        res.edit_field !== 'gender';
      if (wasAccepted) {
        setIsGenderEditing(false);
        setIsGenderManualMode(false);
        setEditField((prev) => (prev === 'gender' ? null : prev));
        setGenderErrorHint(null);
        setUseManualTextFallback(false);
        if (
          isEditing &&
          !res.awaiting_field &&
          !res.edit_field &&
          !res.pending_confirmation
        ) {
          setIsEditing(false);
        }
      } else {
        setIsGenderEditing(true);
        setGenderErrorHint('Please choose a valid gender option or enter a custom label under Other.');
      }
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  async function handlePhoneSend(e164: string, display: string) {
    if (!sessionId || isSending) return;
    const alreadySaved = Boolean(appData.emergency_contact_phone);
    const payload = alreadySaved ? `Update emergency phone to ${e164}` : e164;
    const submittedCountryIso = phoneCountryIso;
    const submittedDigits = phoneDigits;

    setMessages((prev) => [...prev, { role: 'user', content: payload }]);
    setIsSending(true);
    setError(null);
    setPhoneErrorHint(null);

    try {
      const res = await chatbotApi.respond(sessionId, payload);
      applyResponse(res, {
        submittedPhone: {
          e164,
          countryIso: submittedCountryIso,
          digits: submittedDigits,
        },
      });
      const pendingPhone = res.pending_confirmation
        ? buildPhoneConfirmFromPending(
            res.pending_confirmation,
            submittedCountryIso,
          )
        : null;
      const savedMatch = res.application_data.emergency_contact_phone === e164;
      const defaultIso = resolveCountryFromNationality(
        res.application_data.nationality || appData.nationality,
      ).iso;
      const regionDiffers = submittedCountryIso !== defaultIso;
      const hasRejectionNote = Boolean(
        res.rejected_corrections?.emergency_contact_phone,
      );
      const looksLikeConfirmPrompt =
        regionDiffers &&
        !hasRejectionNote &&
        !savedMatch &&
        /confirm|right|keep|correct|sure|differ|mismatch|us|uk|\+/i.test(
          res.message,
        );

      if (pendingPhone) {
        setIsPhoneEditing(false);
        setPhoneCountryIso(pendingPhone.countryIso);
        setPhoneCountryTouched(true);
        setPhoneDigits(pendingPhone.digits);
        setPhoneConfirm(pendingPhone);
        setPhoneErrorHint(null);
      } else if (savedMatch) {
        setIsPhoneEditing(false);
        setEditField((prev) =>
          prev === 'emergency_contact_phone' ? null : prev,
        );
        setPhoneConfirm({
          e164,
          display,
          countryIso: submittedCountryIso,
          digits: submittedDigits,
          needsBackendConfirm: false,
        });
        if (
          isEditing &&
          !res.awaiting_field &&
          !res.edit_field &&
          !res.pending_confirmation
        ) {
          setIsEditing(false);
        }
      } else if (looksLikeConfirmPrompt) {
        setIsPhoneEditing(false);
        setPhoneCountryIso(submittedCountryIso);
        setPhoneCountryTouched(true);
        setPhoneDigits(submittedDigits);
        setPhoneConfirm({
          e164,
          display,
          countryIso: submittedCountryIso,
          digits: submittedDigits,
          needsBackendConfirm: true,
        });
      } else {
        setPhoneConfirm(null);
        setPhoneCountryIso(submittedCountryIso);
        setPhoneCountryTouched(true);
        setPhoneDigits(submittedDigits);
        setIsPhoneEditing(true);
        setPhoneErrorHint(
          'Could not verify this number. Please check and edit it, or reply in chat.',
        );
      }
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  async function handlePhoneConfirm() {
    if (!phoneConfirm || !sessionId || isSending) return;
    if (!phoneConfirm.needsBackendConfirm) {
      setPhoneConfirm(null);
      setIsPhoneEditing(false);
      setEditField((prev) =>
        prev === 'emergency_contact_phone' ? null : prev,
      );
      setPhoneDigits('');
      setPhoneCountryTouched(false);
      setPhoneErrorHint(null);
      setUseManualTextFallback(false);
      if (isEditing && !awaitingField) {
        setIsEditing(false);
      }
      return;
    }

    const confirmedE164 = phoneConfirm.e164;
    const confirmedCountryIso = phoneConfirm.countryIso;
    const confirmedDigits = phoneConfirm.digits;
    const confirmMsg = `Yes, keep ${confirmedE164}`;
    setMessages((prev) => [...prev, { role: 'user', content: confirmMsg }]);
    setIsSending(true);
    setError(null);
    setPhoneErrorHint(null);

    try {
      const res = await chatbotApi.respond(sessionId, confirmMsg);
      applyResponse(res, {
        submittedPhone: {
          e164: confirmedE164,
          countryIso: confirmedCountryIso,
          digits: confirmedDigits,
        },
      });
      const confirmedSaved =
        res.application_data.emergency_contact_phone === confirmedE164;
      const stillPending =
        res.pending_confirmation?.field === 'emergency_contact_phone';
      if (stillPending || !confirmedSaved) {
        const nextPending = res.pending_confirmation
          ? buildPhoneConfirmFromPending(
              res.pending_confirmation,
              confirmedCountryIso,
            )
          : null;
        setPhoneCountryIso(nextPending?.countryIso ?? confirmedCountryIso);
        setPhoneCountryTouched(true);
        setPhoneDigits(nextPending?.digits ?? confirmedDigits);
        if (nextPending) {
          setPhoneConfirm(nextPending);
          setIsPhoneEditing(false);
        } else {
          setPhoneConfirm(null);
          setIsPhoneEditing(true);
        }
        setPhoneErrorHint(
          'Still waiting for confirmation of this number. Click Confirm again or edit it.',
        );
      } else {
        setPhoneConfirm(null);
        setIsPhoneEditing(false);
        setEditField((prev) =>
          prev === 'emergency_contact_phone' ? null : prev,
        );
        setPhoneDigits('');
        setPhoneCountryTouched(false);
        setPhoneErrorHint(null);
        setUseManualTextFallback(false);
        if (
          isEditing &&
          !res.awaiting_field &&
          !res.edit_field &&
          !res.pending_confirmation
        ) {
          setIsEditing(false);
        }
      }
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  function handlePhoneEdit() {
    if (!phoneConfirm) return;
    setPhoneCountryIso(phoneConfirm.countryIso);
    setPhoneCountryTouched(true);
    setPhoneDigits(phoneConfirm.digits);
    setPhoneConfirm(null);
    setIsPhoneEditing(true);
    setPhoneErrorHint(null);
    setTimeout(() => phoneInputRef.current?.focus(), 0);
  }

  async function handleSwitchToForm() {
    if (!sessionId) return;
    setError(null);
    try {
      const res = await chatbotApi.switchToForm(sessionId);
      sessionStorage.setItem('chatbot_form_data', JSON.stringify(res.form_data));
      sessionStorage.setItem('chatbot_session_id', res.session_id);
      navigate('/enrolment/continue-from-chat');
    } catch (err) {
      setError(getErrorMessage(err));
    }
  }

  async function handleEditInChat() {
    if (!sessionId) return;
    setIsSending(true);
    setIsEditing(true);
    setError(null);
    try {
      const res = await chatbotApi.respond(sessionId, '__edit_details__');
      applyResponse(res);
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  async function handleContinueToSchools() {
    if (!sessionId) return;
    setIsSending(true);
    setError(null);
    try {
      const res = await chatbotApi.respond(sessionId, '__continue_to_schools__');
      applyResponse(res);
      if (res.schools === undefined) {
        await loadSchools(sessionId);
      }
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  async function handleConfirmSchools() {
    if (!sessionId || activeSelected.length === 0) return;
    setIsSending(true);
    setError(null);
    try {
      const msg = `__select_schools__:${activeSelected.join(',')}`;
      const res = await chatbotApi.respond(sessionId, msg);
      applyResponse(res);
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  async function handleSubmitApplication() {
    if (!sessionId || activeSelected.length === 0) return;

    if (!birthCert || !photo) {
      setDocError('Birth certificate and photograph are required.');
      return;
    }

    const missingExtra = schoolExtraDocs.filter((d) => !extraDocs[d]);
    if (missingExtra.length > 0) {
      const labels = missingExtra.map(
        (d) => EXTRA_DOC_LABELS[d] || d.replace(/_/g, ' '),
      );
      setDocError(`Required by selected school(s): ${labels.join(', ')}`);
      return;
    }

    setSubmitting(true);
    setDocError(null);
    setError(null);
    try {
      const app = await applicationsApi.create({
        school_id: activeSelected[0],
        form_data: appData as any,
        method: 'agentic',
      });

      await applicationsApi.uploadDocument(app.id, birthCert, 'birth_cert');
      await applicationsApi.uploadDocument(app.id, photo, 'photo');
      if (transcripts) {
        await applicationsApi.uploadDocument(app.id, transcripts, 'transcript');
      }

      for (const docKey of schoolExtraDocs) {
        const file = extraDocs[docKey];
        if (file) {
          await applicationsApi.uploadDocument(app.id, file, docKey);
        }
      }

      if (activeSelected.length === 1) {
        await applicationsApi.submit(app.id);
      } else {
        await apiClient.post('/applications/submit-multi', {
          application_id: app.id,
          school_ids: activeSelected,
        });
      }

      const res = await chatbotApi.respond(sessionId, '__application_submitted__');
      applyResponse(res);
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleApplyMoreSchools() {
    if (!sessionId) return;
    setIsSending(true);
    setError(null);
    setBirthCert(null);
    setPhoto(null);
    setTranscripts(null);
    setExtraDocs({});
    setSelectedSchoolIds(new Set());
    try {
      const res = await chatbotApi.respond(sessionId, '__apply_more_schools__');
      applyResponse(res);
      if (res.schools === undefined) {
        await loadSchools(sessionId);
      }
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setIsSending(false);
    }
  }

  function toggleSchool(id: string) {
    const school = schools.find((s) => s.id === id);
    if (school?.status !== 'active') return;
    if (alreadySubmittedSchoolIds.has(id)) return;
    setSelectedSchoolIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function handleBackToList() {
    setView('list');
    resetChatState();
    queryClient.invalidateQueries({ queryKey: ['chatbot', 'sessions'] });
  }

  async function handleDeleteSessions(ids: string[]) {
    if (ids.length === 0) return;
    try {
      await chatbotApi.deleteSessions(ids);
      queryClient.setQueryData<SessionListItem[]>(['chatbot', 'sessions'], (prev) =>
        (prev ?? []).filter((s) => !ids.includes(s.session_id)),
      );
      setSelectedSessionIds(new Set());
      setSelectMode(false);
    } catch (err) {
      setError(getErrorMessage(err));
    }
  }

  function toggleSessionSelect(id: string) {
    setSelectedSessionIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function getSessionStatusLabel(s: SessionListItem) {
    if ((s.status === 'submitted' || s.status === 'completed') && s.submitted_school_count > 0) {
      return {
        label: `Submitted (${s.submitted_school_count} school${s.submitted_school_count > 1 ? 's' : ''})`,
        color: 'bg-purple-100 text-purple-700',
      };
    }
    return STATUS_STYLES[s.status] || STATUS_STYLES.active;
  }

  const filteredSessions = useMemo(() => {
    if (!sessionSearch.trim()) return sessions;
    const q = sessionSearch.trim().toLowerCase();
    return sessions.filter(
      (s) =>
        (s.student_name || '').toLowerCase().includes(q) ||
        (s.status || '').toLowerCase().includes(q),
    );
  }, [sessions, sessionSearch]);

  const filteredSchools = schools;

  const activeSelected = useMemo(() => {
    return [...selectedSchoolIds].filter((id) => {
      const s = schools.find((sch) => sch.id === id);
      return s?.status === 'active';
    });
  }, [selectedSchoolIds, schools]);

  const schoolExtraDocs = useMemo(() => {
    const docSet = new Set<string>();
    for (const id of activeSelected) {
      const school = schools.find((s) => s.id === id);
      for (const doc of school?.required_documents ?? []) {
        if (doc !== 'birth_cert' && doc !== 'photo' && doc !== 'transcript') {
          docSet.add(doc);
        }
      }
    }
    return [...docSet];
  }, [activeSelected, schools]);

  if (view === 'list') {
    return (
      <div className="page-container max-w-3xl space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex min-w-0 items-center gap-2 sm:gap-3">
            <Link
              to="/dashboard"
              aria-label="Back to dashboard"
              className="inline-flex h-11 w-11 min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl text-slate-400 transition hover:bg-slate-100 hover:text-brand-600"
            >
              <ArrowLeft className="h-5 w-5" />
            </Link>
            <div className="flex min-w-0 items-center gap-2">
              <EnrollmentMascot size="md" />
              <div className="min-w-0">
                <h1 className="truncate text-lg font-bold text-slate-900">
                  Enrollment Assistant
                </h1>
                <p className="text-sm text-slate-500">
                  Chat with our AI assistant to fill your application
                </p>
              </div>
            </div>
          </div>
          <NatureMotionToggle compact />
        </div>

        <Button onClick={startNewChat} className="w-full shadow-glow">
          <Plus className="h-4 w-4" />
          Start new conversation
        </Button>

        {error && (
          <div className="rounded-lg bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}
          </div>
        )}

        {sessionsLoading ? (
          <div className="flex items-center justify-center py-12">
            <Loader2 className="h-6 w-6 animate-spin text-brand-500" />
          </div>
        ) : sessions.length > 0 ? (
          <div className="space-y-3">
            <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between">
              <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500">
                Recent conversations
              </h2>
              <div className="flex flex-wrap items-center gap-2">
                {selectMode ? (
                  <>
                    <span className="text-xs text-slate-500">
                      {selectedSessionIds.size} selected
                    </span>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => {
                        if (selectedSessionIds.size === filteredSessions.length) {
                          setSelectedSessionIds(new Set());
                        } else {
                          setSelectedSessionIds(new Set(filteredSessions.map((s) => s.session_id)));
                        }
                      }}
                      className="text-xs"
                    >
                      {selectedSessionIds.size === filteredSessions.length ? 'Deselect All' : 'Select All'}
                    </Button>
                    <Button
                      size="sm"
                      onClick={() => handleDeleteSessions([...selectedSessionIds])}
                      disabled={selectedSessionIds.size === 0}
                      className="bg-red-600 text-xs hover:bg-red-700"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      Delete ({selectedSessionIds.size})
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => {
                        setSelectMode(false);
                        setSelectedSessionIds(new Set());
                      }}
                      className="text-xs"
                    >
                      Cancel
                    </Button>
                  </>
                ) : (
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => setSelectMode(true)}
                    className="text-xs"
                  >
                    Select
                  </Button>
                )}
                <div className="relative min-w-0 flex-1 sm:flex-none">
                  <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
                  <input
                    type="text"
                    placeholder="Search by name..."
                    value={sessionSearch}
                    onChange={(e) => setSessionSearch(e.target.value)}
                    className="min-h-[44px] w-full rounded-xl border border-slate-200 bg-white py-2 pl-9 pr-3 text-base shadow-sm transition focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-400/20 sm:w-56 sm:text-sm"
                  />
                </div>
              </div>
            </div>
            {filteredSessions.map((s) => {
              const style = getSessionStatusLabel(s);
              const isSwitchedToForm = s.status === 'switched_to_form';
              const canResume = s.status === 'active' || s.status === 'completed' || s.status === 'abandoned' || s.status === 'submitted' || isSwitchedToForm;
              return (
                <motion.div
                  key={s.session_id}
                  initial={{ opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  className="rounded-xl border border-slate-200/80 bg-white/90 p-4 shadow-soft transition hover:shadow-card"
                >
                  <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                    <div className="flex min-w-0 items-center gap-3">
                      {selectMode && (
                        <input
                          type="checkbox"
                          checked={selectedSessionIds.has(s.session_id)}
                          onChange={() => toggleSessionSelect(s.session_id)}
                          className="h-5 w-5 shrink-0 rounded text-brand-600 focus:ring-brand-500"
                        />
                      )}
                      <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-brand-50">
                        <MessageSquare className="h-4 w-4 text-brand-500" />
                      </div>
                      <div className="min-w-0">
                        <p className="truncate text-sm font-medium text-slate-900">
                          {s.student_name || 'Untitled application'}
                        </p>
                        <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-slate-400">
                          <span>{TOPIC_LABELS[s.current_topic] || s.current_topic}</span>
                          <span>&middot;</span>
                          <span>{s.completeness}% complete</span>
                          {s.updated_at && (
                            <>
                              <span>&middot;</span>
                              <span>{new Date(s.updated_at).toLocaleDateString()}</span>
                            </>
                          )}
                        </div>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 sm:shrink-0">
                      <span className={`rounded-full px-2.5 py-1 text-xs font-medium ${style.color}`}>
                        {style.label}
                      </span>
                      {canResume && !selectMode && (
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={async () => {
                            if (isSwitchedToForm) {
                              try {
                                const res = await chatbotApi.switchToForm(s.session_id);
                                sessionStorage.setItem('chatbot_form_data', JSON.stringify(res.form_data));
                                sessionStorage.setItem('chatbot_session_id', res.session_id);
                                navigate('/enrolment/continue-from-chat');
                              } catch (err) {
                                setError(getErrorMessage(err));
                              }
                            } else {
                              resumeChat(s.session_id);
                            }
                          }}
                        >
                          {isSwitchedToForm ? 'Continue in Form' : s.status === 'submitted' ? 'View' : s.status === 'completed' ? 'Continue' : 'Resume'}
                        </Button>
                      )}
                      {!selectMode && (
                        <button
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDeleteSessions([s.session_id]);
                          }}
                          className="flex h-11 w-11 min-h-[44px] min-w-[44px] items-center justify-center rounded-xl text-slate-400 transition hover:bg-red-50 hover:text-red-500"
                          title="Delete conversation"
                          aria-label="Delete conversation"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      )}
                    </div>
                  </div>
                  <div className="mt-2">
                    <div className="h-1.5 w-full rounded-full bg-slate-100">
                      <div
                        className="h-1.5 rounded-full bg-gradient-to-r from-brand-500 to-purple-500 transition-all"
                        style={{ width: `${s.completeness}%` }}
                      />
                    </div>
                  </div>
                </motion.div>
              );
            })}
          </div>
        ) : (
          <div className="rounded-xl border border-dashed border-slate-200 bg-slate-50/50 py-12 text-center">
            <Bot className="mx-auto h-10 w-10 text-slate-300" />
            <p className="mt-3 text-sm text-slate-500">
              No conversations yet. Start a new one to begin your application!
            </p>
          </div>
        )}
      </div>
    );
  }

  return (
    <div
      className="flex h-full min-h-0 flex-1 flex-col overflow-hidden"
      style={viewportStyle}
    >
      <div className="shrink-0 border-b border-slate-200/60 bg-white/80 px-3 py-2.5 shadow-sm backdrop-blur-lg sm:px-4 sm:py-3">
        <div className="mx-auto flex max-w-3xl items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-1.5 sm:gap-3">
            <button
              type="button"
              onClick={handleBackToList}
              aria-label="Back to conversations"
              className="inline-flex h-11 w-11 min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl text-slate-400 transition hover:bg-slate-100 hover:text-brand-600"
            >
              <ArrowLeft className="h-5 w-5" />
            </button>
            <div className="flex min-w-0 items-center gap-2">
              <EnrollmentMascot
                size="sm"
                isSending={isSending}
                messageCount={messages.length}
                completeness={completeness}
                isSubmitted={isSubmitted}
              />
              <div className="min-w-0">
                <h1 className="truncate text-sm font-bold text-slate-900">
                  Enrollment Assistant
                </h1>
                <p className="truncate text-xs text-slate-400">
                  {TOPIC_LABELS[currentTopic] || currentTopic}
                </p>
              </div>
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-1.5 sm:gap-2">
            <NatureMotionToggle compact />
            {!isSubmitted && (
              <Button
                variant="outline"
                size="sm"
                onClick={handleSwitchToForm}
                disabled={!sessionId}
                className="px-2.5 sm:px-3.5"
                aria-label="Switch to form"
              >
                <FileText className="h-4 w-4 shrink-0" />
                <span className="hidden sm:inline">Switch to form</span>
                <span className="text-xs sm:hidden">Form</span>
              </Button>
            )}
          </div>
        </div>

        <div className="mx-auto mt-2 max-w-3xl">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>Progress</span>
            <span className="font-semibold text-brand-600">{completeness}%</span>
          </div>
          <div className="progress-bar mt-1">
            <div
              className="progress-bar-fill"
              style={{ width: `${completeness}%` }}
            />
          </div>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3 py-4 sm:px-4 sm:py-6">
        <div className="mx-auto max-w-3xl space-y-4">
          {messages.map((msg, i) => (
            <motion.div
              key={i}
              initial={{ opacity: 0, y: 8 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.3 }}
              className={`flex gap-3 ${
                msg.role === 'user' ? 'justify-end' : 'justify-start'
              }`}
            >
              {msg.role === 'assistant' && (
                <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand-100 to-purple-100">
                  <Bot className="h-4 w-4 text-brand-600" />
                </div>
              )}
              <div
                className={`max-w-[85%] sm:max-w-[80%] break-words [overflow-wrap:anywhere] rounded-2xl px-4 py-2.5 text-sm leading-relaxed whitespace-pre-line ${
                  msg.role === 'user'
                    ? 'bg-gradient-to-r from-brand-600 to-brand-500 text-white shadow-glow'
                    : 'bg-white/80 text-slate-700 shadow-card ring-1 ring-slate-200/40 backdrop-blur-sm'
                }`}
              >
                {msg.content}
              </div>
              {msg.role === 'user' && (
                <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-slate-100">
                  <User className="h-4 w-4 text-slate-500" />
                </div>
              )}
            </motion.div>
          ))}

          {showNoSavedChildrenCue && (
            <motion.div
              initial={{ opacity: 0, y: 6 }}
              animate={{ opacity: 1, y: 0 }}
              className="ml-0 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-brand-200/60 bg-brand-50/50 px-3.5 py-2.5 text-xs text-slate-600 backdrop-blur-sm sm:ml-11"
            >
              <span className="flex items-center gap-2">
                <UserCircle className="h-4 w-4 shrink-0 text-brand-600" />
                <span>
                  No saved children in your profile yet. Continue chatting below or add one in Children.
                </span>
              </span>
              <Link
                to="/profile/children"
                className="inline-flex min-h-[44px] shrink-0 items-center gap-1 rounded-xl border border-brand-200 bg-white px-3 py-2 text-xs font-medium text-brand-700 shadow-sm transition hover:border-brand-300 hover:bg-brand-50"
              >
                Go to Children
                <ArrowRight className="h-3.5 w-3.5" />
              </Link>
            </motion.div>
          )}

          {/* Child picker card */}
          {isChildSelectionCardActive && (
            <motion.div
              initial={{ opacity: 0, scale: 0.95 }}
              animate={{ opacity: 1, scale: 1 }}
              className="rounded-2xl border border-brand-200/60 bg-brand-50/70 p-5 backdrop-blur-sm"
            >
              <p className="mb-3 text-sm font-semibold text-brand-800">
                Select a child from your profile, or continue to add a new child:
              </p>
              <div className="space-y-2">
                {children.map((child) => (
                  <button
                    key={child.id}
                    onClick={() => handleSelectChild(child)}
                    className="flex min-h-[44px] w-full items-center gap-3 rounded-xl border border-slate-200 bg-white p-3 text-left transition hover:border-brand-400 hover:shadow-sm"
                  >
                    <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-brand-100">
                      <UserCircle className="h-5 w-5 text-brand-600" />
                    </div>
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium text-slate-900">
                        {child.name}
                      </p>
                      <p className="text-xs text-slate-500">
                        {child.dob || 'DOB not set'} · {child.gender || 'Gender not set'}
                      </p>
                    </div>
                  </button>
                ))}
                <button
                  onClick={handleNewChildInstead}
                  className="min-h-[44px] w-full rounded-xl border border-dashed border-slate-300 p-3 text-center text-sm text-slate-500 transition hover:border-brand-400 hover:bg-brand-50 hover:text-brand-700"
                >
                  <Plus className="mr-1 inline-block h-4 w-4" />
                  Add a new child instead
                </button>
              </div>
            </motion.div>
          )}

          {/* Review summary card */}
          {isReview && !isSubmitted && (
            <motion.div
              initial={{ opacity: 0, scale: 0.95 }}
              animate={{ opacity: 1, scale: 1 }}
              className="rounded-2xl border border-emerald-200/60 bg-white/90 p-5 shadow-card backdrop-blur-sm"
            >
              <div className="mb-3 flex items-center gap-2">
                <CheckCircle2 className="h-5 w-5 text-emerald-600" />
                <p className="text-sm font-semibold text-emerald-800">
                  Application details collected!
                </p>
              </div>

              <div className="mb-4 divide-y divide-slate-100 rounded-lg border border-slate-200 bg-slate-50/50">
                {Object.keys(FIELD_LABELS).map((key) => {
                  const value = appData[key];
                  const isOptional = OPTIONAL_FIELDS.has(key);
                  const isEmpty = !value;
                  const isNoneVal = value === 'None' || value === 'No';
                  const isSkippedOptional =
                    isOptional && (isEmpty || (isNoneVal && !NONE_ANSWER_FIELDS.has(key)));
                  const isExplicitNone = isOptional && isNoneVal && NONE_ANSWER_FIELDS.has(key);
                  const displayValue = isSkippedOptional
                    ? 'Not provided'
                    : isExplicitNone
                      ? 'None'
                      : value || '—';
                  const isMuted = isSkippedOptional || isExplicitNone || isEmpty;
                  const rejectedNote = rejectedCorrections[key];
                  return (
                    <div key={key} className="px-3 py-2 text-xs">
                      <div className="flex flex-col gap-0.5 sm:flex-row sm:items-baseline sm:justify-between sm:gap-3">
                        <span className="text-slate-500">
                          {FIELD_LABELS[key] || key.replace(/_/g, ' ')}
                          {isOptional && (
                            <span className="ml-1 text-slate-400">(Optional)</span>
                          )}
                        </span>
                        <span className={`break-words font-medium sm:text-right ${isMuted ? 'text-slate-400' : 'text-slate-900'}`}>
                          {displayValue}
                        </span>
                      </div>
                      {rejectedNote && (
                        <p className="mt-1 text-[11px] text-amber-700">
                          Kept {rejectedNote.kept_value} (ignored invalid update: &ldquo;{rejectedNote.attempted_value}&rdquo;)
                        </p>
                      )}
                    </div>
                  );
                })}
              </div>

              <div className="flex flex-wrap gap-3">
                <Button size="sm" onClick={handleContinueToSchools} className="shadow-glow">
                  <SchoolIcon className="h-3.5 w-3.5" />
                  Select Schools
                </Button>
                <Button variant="outline" size="sm" onClick={handleEditInChat}>
                  Edit Details
                </Button>
              </div>
            </motion.div>
          )}

          {/* School selection card */}
          {isSchools && !isSubmitted && (
            <motion.div
              initial={{ opacity: 0, scale: 0.95 }}
              animate={{ opacity: 1, scale: 1 }}
              className="rounded-2xl border border-blue-200/60 bg-white/90 p-5 shadow-card backdrop-blur-sm"
            >
              <div className="mb-3 flex items-center gap-2">
                <SchoolIcon className="h-5 w-5 text-blue-600" />
                <p className="text-sm font-semibold text-blue-800">
                  Select Schools to Apply
                </p>
              </div>

              {alreadySubmittedSchoolIds.size > 0 && (
                <div className="mb-3 rounded-lg border border-purple-200 bg-purple-50 px-3 py-2">
                  <p className="text-xs text-purple-700">
                    You've already applied to {alreadySubmittedSchoolIds.size} school{alreadySubmittedSchoolIds.size > 1 ? 's' : ''} for this student.
                    Those are marked as "Already applied" and cannot be selected again.
                  </p>
                </div>
              )}

              {/* Filters */}
              <div className="mb-4 grid gap-2 sm:grid-cols-3">
                <div className="relative">
                  <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
                  <input
                    type="text"
                    placeholder="Search by name..."
                    value={schoolSearch}
                    onChange={(e) => {
                      const nextName = e.target.value;
                      setSchoolSearch(nextName);
                      scheduleManualSchoolSearch({
                        board: schoolFilterBoard,
                        city: schoolFilterCity,
                        name: nextName,
                      });
                    }}
                    onBlur={() => {
                      if (filterTimerRef.current !== undefined) {
                        scheduleManualSchoolSearch(
                          { board: schoolFilterBoard, city: schoolFilterCity, name: schoolSearch },
                          true,
                        );
                      }
                    }}
                    className="min-h-[44px] w-full rounded-xl border border-slate-200 bg-white py-2 pl-9 pr-3 text-base shadow-sm transition focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-400/20 sm:text-sm"
                  />
                </div>
                <Dropdown
                  size="sm"
                  ariaLabel="Filter by board"
                  value={schoolFilterBoard}
                  onChange={(nextBoard) => {
                    setSchoolFilterBoard(nextBoard);
                    scheduleManualSchoolSearch(
                      { board: nextBoard, city: schoolFilterCity, name: schoolSearch },
                      true,
                    );
                  }}
                  options={[
                    { value: '', label: 'All boards' },
                    ...SCHOOL_BOARDS.map((b) => ({ value: b, label: b })),
                  ]}
                />
                <input
                  type="text"
                  placeholder="Filter by city..."
                  value={schoolFilterCity}
                  onChange={(e) => {
                    const nextCity = e.target.value;
                    setSchoolFilterCity(nextCity);
                    scheduleManualSchoolSearch({
                      board: schoolFilterBoard,
                      city: nextCity,
                      name: schoolSearch,
                    });
                  }}
                  onBlur={() => {
                    if (filterTimerRef.current !== undefined) {
                      scheduleManualSchoolSearch(
                        { board: schoolFilterBoard, city: schoolFilterCity, name: schoolSearch },
                        true,
                      );
                    }
                  }}
                  className="min-h-[44px] w-full rounded-xl border border-slate-200 bg-white px-3 py-2 text-base shadow-sm transition focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-400/20 sm:text-sm"
                />
              </div>

              {schoolsLoading ? (
                <div className="flex items-center justify-center py-6">
                  <Loader2 className="h-5 w-5 animate-spin text-brand-500" />
                </div>
              ) : filteredSchools.length === 0 ? (
                <p className="py-4 text-center text-xs text-slate-500">No schools match your filters.</p>
              ) : (
                <div className="max-h-72 space-y-2 overflow-y-auto overscroll-contain">
                  {filteredSchools.map((school) => {
                    const isActive = school.status === 'active';
                    const isAlreadySubmitted = alreadySubmittedSchoolIds.has(school.id);
                    const isDisabled = !isActive || isAlreadySubmitted;
                    const isSelected = selectedSchoolIds.has(school.id);
                    return (
                      <label
                        key={school.id}
                        className={`flex min-h-[44px] flex-wrap items-center gap-3 rounded-xl border p-3 transition sm:flex-nowrap ${
                          isDisabled
                            ? 'cursor-not-allowed border-slate-200 bg-slate-50 opacity-60'
                            : isSelected
                              ? 'cursor-pointer border-brand-500 bg-brand-50 ring-1 ring-brand-500/30'
                              : 'cursor-pointer border-slate-200 hover:border-slate-300 hover:bg-slate-50'
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={isSelected}
                          disabled={isDisabled}
                          onChange={() => toggleSchool(school.id)}
                          className="h-5 w-5 shrink-0 rounded text-brand-600 focus:ring-brand-500 disabled:opacity-50"
                        />
                        <div className="min-w-0 flex-1">
                          <p className="break-words text-xs font-medium text-slate-900">{school.name}</p>
                          <p className="text-[11px] text-slate-500">
                            {school.board} · {school.area}, {school.city}
                          </p>
                        </div>
                        <div className="flex shrink-0 items-center gap-2">
                          {isAlreadySubmitted ? (
                            <span className="rounded-full bg-purple-100 px-2 py-0.5 text-[10px] font-medium text-purple-700">
                              Already applied
                            </span>
                          ) : isActive ? (
                            <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[10px] font-medium text-emerald-700">
                              Active
                            </span>
                          ) : (
                            <div className="text-right">
                              <span className="rounded-full bg-slate-200 px-2 py-0.5 text-[10px] font-medium text-slate-600">
                                Inactive
                              </span>
                              <p className="mt-0.5 text-[10px] text-slate-400">
                                Not accepting applications
                              </p>
                            </div>
                          )}
                          {isSelected && (
                            <CheckCircle2 className="h-4 w-4 text-brand-600" />
                          )}
                        </div>
                      </label>
                    );
                  })}
                </div>
              )}

              {activeSelected.length > 0 && (
                <p className="mt-3 text-xs font-medium text-brand-700">
                  {activeSelected.length} school{activeSelected.length > 1 ? 's' : ''} selected
                </p>
              )}

              <div className="mt-4 flex flex-wrap gap-3">
                <Button
                  size="sm"
                  onClick={handleConfirmSchools}
                  disabled={activeSelected.length === 0 || isSending}
                  loading={isSending}
                  className="w-full whitespace-normal text-center shadow-glow sm:w-auto"
                >
                  <Upload className="h-4 w-4 shrink-0" />
                  Confirm Schools & Upload Documents
                </Button>
              </div>
            </motion.div>
          )}

          {/* Document upload & submit card */}
          {isDocuments && !isSubmitted && (
            <motion.div
              initial={{ opacity: 0, scale: 0.95 }}
              animate={{ opacity: 1, scale: 1 }}
              className="rounded-2xl border border-amber-200/60 bg-white/90 p-5 shadow-card backdrop-blur-sm"
            >
              <div className="mb-3 flex items-center gap-2">
                <Upload className="h-5 w-5 text-amber-600" />
                <p className="text-sm font-semibold text-amber-800">
                  Upload Documents & Submit
                </p>
              </div>

              <p className="mb-4 text-xs text-slate-600">
                Please upload the required documents to complete your application.
              </p>

              <div className="grid gap-4 sm:grid-cols-2">
                <DocumentUpload
                  label="Birth Certificate"
                  required
                  value={birthCert}
                  onChange={setBirthCert}
                />
                <DocumentUpload
                  label="Recent Photograph"
                  required
                  accept=".jpg,.jpeg,.png"
                  value={photo}
                  onChange={setPhoto}
                />
                <DocumentUpload
                  label="Previous Transcripts"
                  value={transcripts}
                  onChange={setTranscripts}
                />
                {schoolExtraDocs.map((docKey) => (
                  <DocumentUpload
                    key={docKey}
                    label={EXTRA_DOC_LABELS[docKey] || docKey.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase())}
                    required
                    value={extraDocs[docKey] || null}
                    onChange={(file) =>
                      setExtraDocs((prev) => ({ ...prev, [docKey]: file }))
                    }
                  />
                ))}
              </div>

              {schoolExtraDocs.length > 0 && (
                <p className="mt-2 text-[10px] text-amber-600">
                  Additional documents required by selected school(s).
                </p>
              )}

              {docError && (
                <p className="mt-3 rounded-lg bg-red-50 px-3 py-2 text-xs text-red-700">
                  {docError}
                </p>
              )}

              <div className="mt-4 flex flex-wrap gap-3">
                <Button
                  onClick={handleSubmitApplication}
                  disabled={submitting || !birthCert || !photo}
                  loading={submitting}
                  className="shadow-glow"
                >
                  Submit to {activeSelected.length || '...'} school
                  {activeSelected.length !== 1 ? 's' : ''}
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={handleApplyMoreSchools}
                  disabled={submitting}
                >
                  <SchoolIcon className="h-3.5 w-3.5" />
                  Change Schools
                </Button>
              </div>
            </motion.div>
          )}

          {/* Success card */}
          {isSubmitted && (
            <motion.div
              initial={{ opacity: 0, scale: 0.95 }}
              animate={{ opacity: 1, scale: 1 }}
              className="rounded-2xl border border-emerald-200/60 bg-gradient-to-br from-emerald-50 to-green-50 p-6 shadow-card backdrop-blur-sm"
            >
              <div className="mb-3 flex items-center gap-2">
                <PartyPopper className="h-6 w-6 text-emerald-600" />
                <p className="text-base font-bold text-emerald-800">
                  Application Submitted!
                </p>
              </div>
              <p className="mb-4 text-sm text-emerald-700">
                Your application has been submitted to {activeSelected.length || 'the selected'} school
                {activeSelected.length !== 1 ? 's' : ''} successfully.
                You'll receive email confirmations from each school.
              </p>
              <div className="flex flex-wrap gap-3">
                <Button size="sm" onClick={() => navigate('/dashboard')}>
                  Go to Dashboard
                </Button>
                <Button size="sm" variant="outline" onClick={handleApplyMoreSchools}>
                  <SchoolIcon className="h-3.5 w-3.5" />
                  Apply to More Schools
                </Button>
                <Button size="sm" variant="outline" onClick={handleBackToList}>
                  Start Another Application
                </Button>
              </div>
            </motion.div>
          )}

          {isSending && (
            <div className="flex gap-3">
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand-100 to-purple-100">
                <Bot className="h-4 w-4 text-brand-600" />
              </div>
              <div className="rounded-2xl bg-white/80 px-4 py-3 shadow-card ring-1 ring-slate-200/40 backdrop-blur-sm">
                <div className="flex items-center gap-1.5">
                  <span className="h-2 w-2 animate-bounce rounded-full bg-brand-400 [animation-delay:0ms]" />
                  <span className="h-2 w-2 animate-bounce rounded-full bg-brand-400 [animation-delay:150ms]" />
                  <span className="h-2 w-2 animate-bounce rounded-full bg-brand-400 [animation-delay:300ms]" />
                </div>
              </div>
            </div>
          )}

          {isLoading && messages.length === 0 && (
            <div className="flex items-center justify-center py-12">
              <Loader2 className="h-6 w-6 animate-spin text-brand-500" />
            </div>
          )}

          <div ref={bottomRef} />
        </div>
      </div>

      {error && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          className="border-t border-red-200/60 bg-red-50/80 px-4 py-2 text-center text-sm text-red-700 backdrop-blur-sm"
        >
          {error}
        </motion.div>
      )}

      {!hideTextInput && (
        <div
          data-nature-quiet="true"
          className="shrink-0 border-t border-slate-200/60 bg-white/85 px-3 pt-2.5 pb-[max(0.75rem,env(safe-area-inset-bottom))] backdrop-blur-lg sm:px-4 sm:py-3"
        >
          <div className="max-h-[48dvh] overflow-y-auto overscroll-contain">
          {!isChildSelectionPending && activePicker === 'phone' && (
            <PhoneInputBar
              countryIso={phoneCountryIso}
              digits={phoneDigits}
              onChangeCountry={(iso) => {
                setPhoneCountryIso(iso);
                setPhoneCountryTouched(true);
                setPhoneErrorHint(null);
              }}
              onChangeDigits={(next) => {
                setPhoneDigits(next);
                setPhoneErrorHint(null);
              }}
              onSend={handlePhoneSend}
              confirmState={phoneConfirm}
              onConfirm={handlePhoneConfirm}
              onEdit={handlePhoneEdit}
              onCancelEdit={
                isPhoneEditing ||
                (editField === 'emergency_contact_phone' &&
                  Boolean(appData.emergency_contact_phone))
                  ? () => {
                      setIsPhoneEditing(false);
                      setPhoneErrorHint(null);
                      setEditField((prev) =>
                        prev === 'emergency_contact_phone' ? null : prev,
                      );
                      setUseManualTextFallback(false);
                      if (
                        awaitingField === 'emergency_contact_phone' &&
                        Boolean(appData.emergency_contact_phone)
                      ) {
                        setAwaitingField(null);
                      }
                    }
                  : undefined
              }
              disabled={isSending || !sessionId}
              errorHint={phoneErrorHint}
              inputRef={phoneInputRef}
            />
          )}
          {!isChildSelectionPending && activePicker === 'dob' && (
            <DatePickerBar
              value={dobValue}
              onChange={(iso) => {
                setDobValue(iso);
                setDobErrorHint(null);
              }}
              onSend={handleDobSend}
              onCancelEdit={
                (isDobEditing && awaitingField !== 'date_of_birth') ||
                (editField === 'date_of_birth' && Boolean(appData.date_of_birth))
                  ? () => {
                      setIsDobEditing(false);
                      setDobErrorHint(null);
                      setEditField((prev) =>
                        prev === 'date_of_birth' ? null : prev,
                      );
                      setUseManualTextFallback(false);
                      if (
                        awaitingField === 'date_of_birth' &&
                        Boolean(appData.date_of_birth)
                      ) {
                        setAwaitingField(null);
                      }
                    }
                  : undefined
              }
              isUpdating={Boolean(appData.date_of_birth)}
              disabled={isSending || !sessionId}
              errorHint={dobErrorHint}
            />
          )}
          {!isChildSelectionPending && activePicker === 'gender' && (
            <GenderPickerBar
              currentValue={appData.gender}
              onSelect={handleGenderSelect}
              onManualModeChange={(isManual) => {
                setIsGenderManualMode(isManual);
                if (isManual) setUseManualTextFallback(false);
              }}
              onCancelEdit={
                (isGenderEditing && awaitingField !== 'gender') ||
                (editField === 'gender' && Boolean(appData.gender))
                  ? () => {
                      setIsGenderEditing(false);
                      setIsGenderManualMode(false);
                      setGenderErrorHint(null);
                      setEditField((prev) => (prev === 'gender' ? null : prev));
                      setUseManualTextFallback(false);
                      if (
                        awaitingField === 'gender' &&
                        Boolean(appData.gender)
                      ) {
                        setAwaitingField(null);
                      }
                    }
                  : undefined
              }
              disabled={isSending || !sessionId}
              errorHint={genderErrorHint}
            />
          )}
          {hasPendingAgeMismatch && activePicker === null && ageGradeWarning && (
            <AgeMismatchBar
              warning={ageGradeWarning}
              isEditingGrade={isGradeEditing}
              onChangeDob={handleAgeMismatchChangeDob}
              onChangeGrade={handleAgeMismatchChangeGrade}
              onCancelGradeEdit={() => setIsGradeEditing(false)}
              disabled={isSending || !sessionId}
            />
          )}
          </div>
          <form
            onSubmit={sendMessage}
            className="mx-auto flex max-w-3xl items-center gap-2"
          >
            <input
              ref={inputRef}
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder={
                isSending
                  ? 'Waiting for response...'
                  : pickerLocksTextInput
                    ? activePicker === 'phone'
                      ? phoneConfirm
                        ? 'Please confirm or edit the phone number above...'
                        : 'Use the phone input above to enter the number...'
                      : activePicker === 'dob'
                        ? 'Use the calendar above to select date of birth...'
                        : isGenderManualMode
                          ? 'Use the custom gender input above...'
                          : 'Use the buttons above to choose gender...'
                    : isGradeEditing
                      ? 'Enter the corrected grade (e.g. Grade 8, Nursery, LKG)...'
                      : isEditing
                        ? 'e.g. "change the name to Ravi" or "update DOB to 2015-03-10"...'
                        : isSchools
                          ? 'Filter schools, e.g. "Show CBSE schools in Noida"...'
                          : 'Type your message...'
              }
              disabled={isSending || !sessionId || pickerLocksTextInput}
              className="min-h-[44px] min-w-0 flex-1 rounded-xl border border-slate-200 bg-white/80 px-4 py-2.5 text-base shadow-sm backdrop-blur-sm transition-all focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-400/20 focus:shadow-glow disabled:opacity-50"
              autoFocus
            />
            <button
              type="submit"
              aria-label="Send message"
              disabled={!input.trim() || isSending || !sessionId || pickerLocksTextInput}
              className="flex h-11 w-11 min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl bg-gradient-to-r from-brand-600 to-brand-500 text-white shadow-glow transition-all hover:from-brand-700 hover:to-brand-600 active:scale-95 disabled:opacity-40 disabled:shadow-none"
            >
              <SendHorizontal className="h-4 w-4" />
            </button>
          </form>
          {activePicker !== null &&
            !(activePicker === 'gender' && isGenderManualMode) && (
            <div className="mx-auto mt-1 flex max-w-3xl justify-end">
              <button
                type="button"
                onClick={() => {
                  const next = !useManualTextFallback;
                  setUseManualTextFallback(next);
                  setTimeout(() => {
                    if (next) inputRef.current?.focus();
                    else if (activePicker === 'phone') phoneInputRef.current?.focus();
                  }, 0);
                }}
                disabled={isSending || !sessionId}
                className="inline-flex min-h-[44px] items-center px-2 text-xs font-medium text-slate-500 underline-offset-2 transition hover:text-brand-600 hover:underline disabled:opacity-50"
              >
                {useManualTextFallback
                  ? activePicker === 'phone'
                    ? 'Use phone widget instead'
                    : activePicker === 'dob'
                      ? 'Use calendar instead'
                      : 'Use gender buttons instead'
                  : 'Type manually'}
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
