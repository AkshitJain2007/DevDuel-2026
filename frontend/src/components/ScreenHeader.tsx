import { useNavigate } from 'react-router-dom';
import { Wordmark } from './Wordmark';

interface ScreenHeaderProps {
  suffix?: 'GO' | 'GR';
  backTo?: string;
  title?: string;
}

export function ScreenHeader({ suffix = 'GR', backTo, title }: ScreenHeaderProps) {
  const navigate = useNavigate();
  return (
    <header className="screen-header">
      {backTo ? (
        <button className="back-button" onClick={() => navigate(backTo)} aria-label="Go back">
          ‹
        </button>
      ) : null}
      {title ? <h1 className="screen-header__title">{title}</h1> : <Wordmark suffix={suffix} className="wordmark--small" />}
    </header>
  );
}
