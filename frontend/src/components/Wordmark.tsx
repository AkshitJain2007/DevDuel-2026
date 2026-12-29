interface WordmarkProps {
  suffix?: 'GO' | 'GR';
  className?: string;
}

export function Wordmark({ suffix = 'GO', className = '' }: WordmarkProps) {
  return (
    <div className={`wordmark ${className}`} aria-label={`P!N${suffix}`}>
      <span>P</span><span className="wordmark__bang">!</span><span>N{suffix}</span>
    </div>
  );
}
