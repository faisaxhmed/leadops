import { Link } from "react-router-dom";

export function Brand() {
  return (
    <div className="brand">
      <span className="brand__mark" aria-hidden="true" />
      <span className="brand__name">LeadOps</span>
    </div>
  );
}

export function MainNav({ active }: { active: "overview" | "enquiries" }) {
  return (
    <nav className="main-nav" aria-label="Main">
      <Link to="/" className="main-nav__link" aria-current={active === "overview" ? "page" : undefined}>
        Overview
      </Link>
      <Link to="/enquiries" className="main-nav__link" aria-current={active === "enquiries" ? "page" : undefined}>
        Enquiries
      </Link>
      <Link to="/activity" className="main-nav__link">
        Activity
      </Link>
      <Link to="/performance" className="main-nav__link">
        Performance
      </Link>
    </nav>
  );
}
