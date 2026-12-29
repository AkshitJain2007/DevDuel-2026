const stars = [
  [7, 4, 'x'], [34, 2, 'dot'], [71, 5, 'x'], [87, 14, 'dot'],
  [18, 12, 'x'], [57, 17, 'dot'], [82, 23, 'x'], [5, 29, 'dot'],
  [42, 32, 'x'], [69, 39, 'dot'], [93, 44, 'x'], [22, 48, 'dot'],
  [55, 54, 'x'], [8, 59, 'dot'], [77, 64, 'x'], [36, 70, 'dot'],
  [94, 76, 'x'], [17, 82, 'dot'], [58, 88, 'x'], [81, 95, 'dot'],
] as const;

export function Starfield() {
  return (
    <div className="starfield" aria-hidden="true">
      {stars.map(([left, top, type], index) => (
        <span
          className={`starfield__mark starfield__mark--${type}`}
          key={`${left}-${top}-${index}`}
          style={{ left: `${left}%`, top: `${top}%` }}
        >
          {type === 'x' ? '✳' : ''}
        </span>
      ))}
    </div>
  );
}
