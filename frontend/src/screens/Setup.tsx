import { useId, useState, type FormEvent } from "react";

import { isValidReviewerId, reviewerIdFor, saveReviewer, type Reviewer } from "../reviewer";
import { Brand } from "./Brand";

/** One-time setup in this browser: the name LeadOps greets and records as the reviewer.
 * It is not a login. */
export function SetupScreen({ onDone }: { onDone: (reviewer: Reviewer) => void }) {
  const nameId = useId();
  const idId = useId();
  const [name, setName] = useState("");
  const [customId, setCustomId] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const derived = reviewerIdFor(name);
  const needsId = name.trim() !== "" && derived === "";
  const reviewerId = needsId ? customId.trim() : derived;

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!name.trim()) {
      setProblem("Please enter your name.");
      return;
    }
    if (!isValidReviewerId(reviewerId)) {
      setProblem("Use letters, digits, dots, dashes or underscores for how you are recorded.");
      return;
    }
    const reviewer = { displayName: name.trim(), reviewerId };
    if (!saveReviewer(reviewer)) {
      setProblem("This browser could not remember your name. You can still continue.");
    }
    onDone(reviewer);
  }

  return (
    <div className="overview">
      <aside className="overview-panel" aria-label="LeadOps">
        <div className="overview-panel__top">
          <Brand />
        </div>
        <div className="overview-panel__bottom">
          <div className="overview-greeting">
            <h1 className="overview-greeting__title">Welcome.</h1>
            <p className="overview-greeting__line">Let's set up this browser.</p>
          </div>
        </div>
      </aside>
      <main className="overview-main overview-main--centered">
        <form className="setup" onSubmit={submit} noValidate>
          <label className="setup__label" htmlFor={nameId}>
            What should we call you?
          </label>
          <input
            id={nameId}
            className="setup__input"
            value={name}
            onChange={(event) => {
              setName(event.target.value);
              setProblem(null);
            }}
            autoComplete="name"
            autoFocus
          />
          {needsId && (
            <>
              <label className="setup__label setup__label--small" htmlFor={idId}>
                How should approvals record you? (letters and digits)
              </label>
              <input
                id={idId}
                className="setup__input"
                value={customId}
                onChange={(event) => {
                  setCustomId(event.target.value);
                  setProblem(null);
                }}
              />
            </>
          )}
          <p className="setup__hint">
            We use your name to greet you and to record who approved each change. It is kept in this browser only and
            is not a login.
            {reviewerId && isValidReviewerId(reviewerId) && (
              <>
                {" "}
                Recorded as <strong>{reviewerId}</strong>.
              </>
            )}
          </p>
          {problem && (
            <p className="setup__problem" role="alert">
              {problem}
            </p>
          )}
          <button type="submit" className="primary-button">
            Continue <span aria-hidden="true">→</span>
          </button>
        </form>
      </main>
    </div>
  );
}
