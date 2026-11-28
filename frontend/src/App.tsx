import { useState } from "react";
import { Route, Routes } from "react-router-dom";

import { isDemo } from "./demo";
import { loadReviewer, type Reviewer } from "./reviewer";
import { ActivityScreen } from "./screens/Activity";
import { EnquiriesScreen } from "./screens/Enquiries";
import { NotBuiltScreen } from "./screens/NotBuilt";
import { OverviewScreen } from "./screens/Overview";
import { PerformanceScreen } from "./screens/Performance";
import { ReviewScreen } from "./screens/Review";
import { SetupScreen } from "./screens/Setup";

export function App() {
  const [reviewer, setReviewer] = useState<Reviewer | null>(() => loadReviewer());
  const [demo] = useState(isDemo);
  return (
    <>
      {demo && (
        <p className="demo-notice" role="note">
          <strong>Demo</strong> Gmail, Salesforce and the AI are simulated. Replies are hand-written examples, not AI
          output.
        </p>
      )}
      {reviewer ? <Screens reviewer={reviewer} /> : <SetupScreen onDone={setReviewer} />}
    </>
  );
}

function Screens({ reviewer }: { reviewer: Reviewer }) {
  return (
    <Routes>
      <Route path="/" element={<OverviewScreen reviewer={reviewer} />} />
      <Route path="/enquiries" element={<EnquiriesScreen reviewer={reviewer} />} />
      <Route path="/enquiries/:gmailId" element={<ReviewScreen reviewer={reviewer} />} />
      <Route path="/activity" element={<ActivityScreen reviewer={reviewer} />} />
      <Route path="/performance" element={<PerformanceScreen reviewer={reviewer} />} />
      <Route path="*" element={<NotBuiltScreen what="This page" />} />
    </Routes>
  );
}
