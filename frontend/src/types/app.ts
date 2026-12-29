export interface UserProfile {
  name: string;
  studentEmail: string;
}

export interface Quest {
  id: string;
  date: string;
  location: string;
  phone?: string;
}

export interface AppStateSnapshot {
  profile: UserProfile;
  pendingPings: Quest[];
  completedPings: Quest[];
}

export interface CreatePingInput {
  location: string;
}
