
export type PingItem = {
  key: string;
  date: string;
  place: string;
  phone: string;
  done: boolean;
};

const STORAGE_KEY = 'pingr-pings';

function today() {
  const d = new Date();
  const two = (n: number) => String(n).padStart(2, '0');

  return `${two(d.getDate())}-${two(d.getMonth() + 1)}-${two(d.getFullYear() % 100)}`;
}

export function getPings(): PingItem[] {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    return stored ? JSON.parse(stored) as PingItem[] : [];
  } catch {
    return [];
  }
}

export function addPing(place: string): PingItem {
  const ping: PingItem = {
    key: `ping-${Date.now()}`,
    date: today(),
    place,
    phone: '',
    done: false,
  };

  const existing = getPings();
  localStorage.setItem(STORAGE_KEY, JSON.stringify([ping, ...existing]));

  return ping;
}
