import { useId, useRef, type KeyboardEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";

import type { Enquiry } from "../api/client";
import {
  CATEGORIES,
  customerDetail,
  customerName,
  defaultSort,
  EMPTY_TAB,
  groupsFor,
  parseCategory,
  parsePriority,
  parseSort,
  rowLine,
  rowTime,
  subjectOf,
  timeLabel,
  type Category,
  type Group,
  type PriorityFilter,
  type SortOrder,
} from "../enquiries/model";
import { priorityOf } from "../overview/model";
import { useOverviewData, type OverviewData } from "../overview/useOverviewData";
import { useSync } from "../overview/useSync";
import type { Reviewer } from "../reviewer";
import { TopBar } from "./TopBar";

const ENQUIRY_LIMIT = 200;

const PRIORITY_CHIPS: { value: PriorityFilter; label: string }[] = [
  { value: "all", label: "All priorities" },
  { value: "high", label: "High" },
  { value: "medium", label: "Medium" },
  { value: "low", label: "Low" },
];

const PRIORITY_WORD = { high: "High priority", medium: "Medium priority", low: "Low priority" } as const;

export function EnquiriesScreen({ reviewer, now = () => new Date() }: { reviewer: Reviewer; now?: () => Date }) {
  const { state, reload } = useOverviewData();
  const data = state.kind === "ready" ? state.data : null;
  const runningRunId = data?.overview.sync_running ? (data.overview.latest_sync?.run_id ?? null) : null;
  const sync = useSync(reviewer.reviewerId, () => void reload(), runningRunId);
  const [params, setParams] = useSearchParams();
  const category = parseCategory(params.get("category"));
  const sort = parseSort(params.get("sort"), category);
  const priority = parsePriority(params.get("priority"));
  const query = params.get("q") ?? "";
  const today = now();

  function update(changes: Record<string, string | null>) {
    const next = new URLSearchParams(params);
    for (const [key, value] of Object.entries(changes)) {
      if (value === null || value === "") next.delete(key);
      else next.set(key, value);
    }
    setParams(next, { replace: true });
  }

  return (
    <div className="workspace">
      <TopBar active="enquiries" runs={data?.runs ?? null} sync={sync.state} onSync={sync.start} now={today} />
      <main className="workspace__main">
        <div className="enquiries-head">
          <div>
            <h1 className="page-title">Enquiries</h1>
            <p className="page-lead">Everything LeadOps has read, sorted by what needs you.</p>
          </div>
          <SearchField value={query} onChange={(value) => update({ q: value })} />
        </div>

        <CategoryTabs
          category={category}
          data={data}
          onSelect={(next) => update({ category: next === "to-decide" ? null : next, sort: null })}
        />

        <div className="filters">
          <div className="chips" role="group" aria-label="Priority">
            {PRIORITY_CHIPS.map((chip) => (
              <button
                key={chip.value}
                type="button"
                className="chip"
                aria-pressed={priority === chip.value}
                onClick={() => update({ priority: chip.value === "all" ? null : chip.value })}
              >
                {chip.label}
              </button>
            ))}
          </div>
          <SortControl
            sort={sort}
            onChange={(next) => update({ sort: next === defaultSort(category) ? null : next })}
          />
        </div>

        <section
          id="enquiries-panel"
          role="tabpanel"
          aria-label={CATEGORIES.find((entry) => entry.id === category)?.label}
          aria-busy={state.kind === "loading"}
        >
          {state.kind === "loading" && <p className="workspace-quiet">Loading enquiries…</p>}
          {state.kind === "error" && (
            <div className="workspace-problem" role="alert">
              <p>We couldn't load your enquiries.</p>
              <button type="button" className="text-button" onClick={() => void reload()}>
                Try again
              </button>
            </div>
          )}
          {data && (
            <EnquiryGroups
              data={data}
              category={category}
              sort={sort}
              priority={priority}
              query={query}
              today={today}
              onClear={() => update({ q: null, priority: null })}
            />
          )}
        </section>
      </main>
    </div>
  );
}

function SearchField({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const id = useId();
  return (
    <div className="search">
      <label htmlFor={id} className="visually-hidden">
        Search enquiries
      </label>
      <svg className="search__icon" viewBox="0 0 16 16" aria-hidden="true">
        <circle cx="7" cy="7" r="4.75" fill="none" stroke="currentColor" strokeWidth="1.5" />
        <path d="M10.5 10.5 14 14" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
      </svg>
      <input
        id={id}
        type="search"
        className="search__input"
        placeholder="Search name, company or subject"
        value={value}
        onChange={(event) => onChange(event.target.value)}
      />
    </div>
  );
}

function stageCount(data: OverviewData | null, category: Category): number | null {
  if (!data) return null;
  const stage = CATEGORIES.find((entry) => entry.id === category)!.stage;
  return data.overview.enquiries_by_stage.find((entry) => entry.stage === stage)?.count ?? 0;
}

function CategoryTabs({
  category,
  data,
  onSelect,
}: {
  category: Category;
  data: OverviewData | null;
  onSelect: (category: Category) => void;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);

  function onKeyDown(event: KeyboardEvent, index: number) {
    const step = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    if (!step) return;
    event.preventDefault();
    const next = (index + step + CATEGORIES.length) % CATEGORIES.length;
    onSelect(CATEGORIES[next]!.id);
    refs.current[next]?.focus();
  }

  return (
    <div className="tabs" role="tablist" aria-label="Enquiries by what they need">
      {CATEGORIES.map((entry, index) => {
        const count = stageCount(data, entry.id);
        const selected = entry.id === category;
        const alert = entry.id === "needs-attention" && (count ?? 0) > 0;
        return (
          <button
            key={entry.id}
            ref={(element) => {
              refs.current[index] = element;
            }}
            type="button"
            role="tab"
            aria-selected={selected}
            tabIndex={selected ? 0 : -1}
            className="tab"
            aria-controls="enquiries-panel"
            onClick={() => onSelect(entry.id)}
            onKeyDown={(event) => onKeyDown(event, index)}
          >
            {entry.label}
            {count !== null && (
              <span className={alert ? "tab__count tab__count--alert" : "tab__count"}>
                {alert && <span className="tab__dot" aria-hidden="true" />}
                {count}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

function SortControl({ sort, onChange }: { sort: SortOrder; onChange: (sort: SortOrder) => void }) {
  const id = useId();
  return (
    <div className="sort">
      <label htmlFor={id} className="sort__label">
        Sorted by
      </label>
      <select id={id} className="sort__select" value={sort} onChange={(event) => onChange(event.target.value as SortOrder)}>
        <option value="priority">Priority first</option>
        <option value="newest">Newest first</option>
      </select>
    </div>
  );
}

function EnquiryGroups({
  data,
  category,
  sort,
  priority,
  query,
  today,
  onClear,
}: {
  data: OverviewData;
  category: Category;
  sort: SortOrder;
  priority: PriorityFilter;
  query: string;
  today: Date;
  onClear: () => void;
}) {
  const groups = groupsFor(data.enquiries, category, { priority, query, sort, now: today });
  const filtered = priority !== "all" || query.trim() !== "";
  if (groups.length === 0) {
    return filtered ? (
      <div className="workspace-empty">
        <p>{query.trim() ? `No enquiries here match "${query.trim()}".` : "No enquiries here with that priority."}</p>
        <button type="button" className="text-button" onClick={onClear}>
          Show all
        </button>
      </div>
    ) : (
      <p className="workspace-empty">{EMPTY_TAB[category]}</p>
    );
  }
  const capped = data.enquiries.length >= ENQUIRY_LIMIT;
  return (
    <>
      {groups.map((group) => (
        <EnquiryGroupView key={group.key} group={group} category={category} today={today} />
      ))}
      {capped && <p className="workspace-quiet workspace-quiet--note">Showing the newest {ENQUIRY_LIMIT} enquiries.</p>}
    </>
  );
}

function EnquiryGroupView({ group, category, today }: { group: Group; category: Category; today: Date }) {
  const headingId = useId();
  return (
    <section className="enquiry-group" aria-labelledby={group.label ? headingId : undefined}>
      {group.label && (
        <h2 id={headingId} className={`group-label group-label--${group.tone}`}>
          {group.tone !== "plain" && <span className="group-label__dot" aria-hidden="true" />}
          {group.label}
        </h2>
      )}
      <ul className="enquiry-cards">
        {group.enquiries.map((enquiry) => (
          <li key={enquiry.gmail_id}>
            <EnquiryCard enquiry={enquiry} category={category} today={today} />
          </li>
        ))}
      </ul>
    </section>
  );
}

const CARD_CTA: Record<Category, string> = { "to-decide": "Review", "needs-attention": "Look into it", done: "View" };

function cardTone(enquiry: Enquiry, category: Category): string {
  if (category === "needs-attention") return "problem";
  if (category === "done") return enquiry.resolution === "added" || enquiry.resolution === "partly_added" ? "done" : "closed";
  return "ready";
}

function EnquiryCard({ enquiry, category, today }: { enquiry: Enquiry; category: Category; today: Date }) {
  const customer = customerName(enquiry);
  const subject = subjectOf(enquiry);
  const line = rowLine(enquiry);
  const priority = priorityOf(enquiry);
  const detail = customerDetail(enquiry);
  const tone = cardTone(enquiry, category);
  return (
    <Link
      to={`/enquiries/${enquiry.gmail_id}`}
      className={`enquiry-card enquiry-card--${tone}`}
      aria-label={`${customer}: ${subject}. ${line}${priority ? `. ${PRIORITY_WORD[priority]}` : ""}`}
    >
      <span className="enquiry-card__top">
        <span className="enquiry-card__who">
          <span className="enquiry-card__name">{customer}</span>
          {detail && (
            <>
              <span className="enquiry-card__detail" aria-hidden="true">
                {" · "}
              </span>
              <span className="enquiry-card__detail">{detail}</span>
            </>
          )}
        </span>
        {priority && (
          <span className={`priority-tag priority-tag--${priority}`}>
            <span className="priority-tag__dot" aria-hidden="true" />
            {PRIORITY_WORD[priority]}
          </span>
        )}
      </span>
      <span className="enquiry-card__subject">{subject}</span>
      <span className="enquiry-card__foot">
        <span className="enquiry-card__status">
          <span className="enquiry-card__dot" aria-hidden="true" />
          {line}
        </span>
        <span className="enquiry-card__end">
          <span className="enquiry-card__time">{timeLabel(rowTime(enquiry), today)}</span>
          <span className={category === "to-decide" ? "card-cta" : "card-cta card-cta--quiet"} aria-hidden="true">
            {CARD_CTA[category]} <span>→</span>
          </span>
        </span>
      </span>
    </Link>
  );
}
