import { Link } from "react-router-dom";

/** Shown for screens that are not part of this version yet. */
export function NotBuiltScreen({ what }: { what: string }) {
  return (
    <main className="not-built">
      <p className="eyebrow">Coming next</p>
      <h1 className="not-built__title">{what} isn't available yet.</h1>
      <p className="not-built__text">
        Nothing has been changed. Decisions can still be made from the command line until this screen is ready.
      </p>
      <Link className="see-all" to="/">
        <span aria-hidden="true">←</span> Back to Overview
      </Link>
    </main>
  );
}
