import { Link } from "react-router-dom";

import type { Tone } from "../activity/model";

/** One line of activity: a tone dot, what happened, and when. */
export function ActivityRow({
  tone,
  time,
  dateTime,
  customer,
  href,
  text,
}: {
  tone: Tone;
  time: string;
  dateTime: string;
  customer?: string;
  href?: string;
  text: string;
}) {
  return (
    <li className={`activity-row activity-row--${tone}`}>
      <span className="activity-row__dot" aria-hidden="true" />
      <span className="activity-row__text">
        {customer && href && (
          <>
            <Link className="activity-row__customer" to={href}>
              {customer}
            </Link>
            <span aria-hidden="true"> · </span>
          </>
        )}
        {text}
      </span>
      <time className="activity-row__time" dateTime={dateTime}>
        {time}
      </time>
    </li>
  );
}
