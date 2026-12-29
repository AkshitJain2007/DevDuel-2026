import type { ButtonHTMLAttributes, ReactNode } from 'react';

interface PixelButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  children: ReactNode;
  compact?: boolean;
}

export function PixelButton({ children, compact = false, className = '', ...props }: PixelButtonProps) {
  return (
    <button
      className={`pixel-button${compact ? ' pixel-button--compact' : ''}${className ? ` ${className}` : ''}`}
      {...props}
    >
      <span>{children}</span>
    </button>
  );
}
