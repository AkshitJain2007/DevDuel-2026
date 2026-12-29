import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { initialCompletedPings, initialPendingPings } from '../data/demoData';
import type { CreatePingInput, Quest, UserProfile } from '../types/app';

interface AppContextValue {
  nameDraft: string;
  emailDraft: string;
  setNameDraft: (value: string) => void;
  setEmailDraft: (value: string) => void;
  profile: UserProfile;
  saveProfile: () => void;
  pendingPings: Quest[];
  completedPings: Quest[];
  createPing: (input: CreatePingInput) => void;
  completePing: (id: string) => void;
}

interface PersistedState {
  nameDraft?: string;
  emailDraft?: string;
  profile?: UserProfile;
  pendingPings?: Quest[];
  completedPings?: Quest[];
}

const STORAGE_KEY = 'pingo-demo-state';
const AppContext = createContext<AppContextValue | null>(null);

function readStoredState(): PersistedState {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as PersistedState) : {};
  } catch {
    return {};
  }
}

function formatDate(date: Date): string {
  const day = String(date.getDate()).padStart(2, '0');
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const year = String(date.getFullYear()).slice(-2);
  return `${day}-${month}-${year}`;
}

export function AppProvider({ children }: { children: ReactNode }) {
  const [stored] = useState<PersistedState>(readStoredState);
  const [nameDraft, setNameDraft] = useState(stored.nameDraft ?? '');
  const [emailDraft, setEmailDraft] = useState(stored.emailDraft ?? '');
  const [profile, setProfile] = useState<UserProfile>(
    stored.profile ?? { name: 'Adrika', studentEmail: '' },
  );
  const [pendingPings, setPendingPings] = useState<Quest[]>(
    stored.pendingPings ?? initialPendingPings,
  );
  const [completedPings, setCompletedPings] = useState<Quest[]>(
    stored.completedPings ?? initialCompletedPings,
  );

  useEffect(() => {
    const state: PersistedState = {
      nameDraft,
      emailDraft,
      profile,
      pendingPings,
      completedPings,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  }, [nameDraft, emailDraft, profile, pendingPings, completedPings]);

  const saveProfile = useCallback(() => {
    setProfile({ name: nameDraft.trim(), studentEmail: emailDraft.trim() });
  }, [emailDraft, nameDraft]);

  const createPing = useCallback(({ location }: CreatePingInput) => {
    const quest: Quest = {
      id: `P-${Date.now()}`,
      date: formatDate(new Date()),
      location: location.trim(),
    };
    setPendingPings((current) => [quest, ...current]);
  }, []);

  const completePing = useCallback((id: string) => {
    const selected = pendingPings.find((quest) => quest.id === id);
    if (!selected) return;
    setPendingPings((current) => current.filter((quest) => quest.id !== id));
    setCompletedPings((current) => [
      { ...selected, phone: selected.phone ?? 'Awaiting response' },
      ...current,
    ]);
  }, [pendingPings]);

  const value = useMemo<AppContextValue>(
    () => ({
      nameDraft,
      emailDraft,
      setNameDraft,
      setEmailDraft,
      profile,
      saveProfile,
      pendingPings,
      completedPings,
      createPing,
      completePing,
    }),
    [
      nameDraft,
      emailDraft,
      profile,
      saveProfile,
      pendingPings,
      completedPings,
      createPing,
      completePing,
    ],
  );

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
}

export function useAppState(): AppContextValue {
  const context = useContext(AppContext);
  if (!context) throw new Error('useAppState must be used inside AppProvider');
  return context;
}
