import type { Quest } from '../types/app';

export const initialPickrQuests: Quest[] = [
  { id: 'Q-127', date: '27-12-26', location: 'Amazon Point' },
  { id: 'Q-123', date: '25-12-26', location: 'Main Gate' },
  { id: 'Q-126', date: '27-12-26', location: 'Amazon Point' },
  { id: 'Q-122', date: '25-12-26', location: 'Main Gate' },
  { id: 'Q-125', date: '27-12-26', location: 'Amazon Point' },
  { id: 'Q-121', date: '25-12-26', location: 'Main Gate' },
  { id: 'Q-124', date: '27-12-26', location: 'Amazon Point' },
  { id: 'Q-120', date: '25-12-26', location: 'Main Gate' },
];

export const initialPendingPings: Quest[] = [
  { id: 'P-207', date: '27-12-26', location: 'Amazon Point' },
  { id: 'P-206', date: '27-12-26', location: 'Main Gate' },
];

export const initialCompletedPings: Quest[] = [
  { id: 'P-205', date: '26-12-26', location: 'Amazon Point', phone: '98765 43210' },
  { id: 'P-204', date: '25-12-26', location: 'Main Gate', phone: '98765 43210' },
  { id: 'P-203', date: '24-12-26', location: 'Amazon Point', phone: '98765 43210' },
  { id: 'P-202', date: '24-12-26', location: 'Main Gate', phone: '98765 43210' },
  { id: 'P-201', date: '23-12-26', location: 'Amazon Point', phone: '98765 43210' },
  { id: 'P-200', date: '22-12-26', location: 'Main Gate', phone: '98765 43210' },
];

export const notifications = [
  'Main building',
  'Amazon point',
  'Main building',
  'Amazon point',
];
