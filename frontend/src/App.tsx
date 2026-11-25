import { useState } from "react";
import { Route, Routes } from "react-router-dom";

import { loadReviewer, type Reviewer } from "./reviewer";
import { ActivityScreen } from "./screens/Activity";
import { EnquiriesScreen } from "./screens/Enquiries";
import { NotBuiltScreen } from "./screens/NotBuilt";
import { OverviewScreen } from "./screens/Overview";
import { ReviewScreen } from "./screens/Review";
import { SetupScreen } from "./screens/Setup";

export function App() {
  const [reviewer, setReviewer] = useState<Reviewer | null>(() => loadReviewer());
  if (!reviewer) return <SetupScreen onDone={setReviewer} />;
  return (
    <Routes>
      <Route path="/" element={<OverviewScreen reviewer={reviewer} />} />
      <Route path="/enquiries" element={<EnquiriesScreen reviewer={reviewer} />} />
      <Route path="/enquiries/:gmailId" element={<ReviewScreen reviewer={reviewer} />} />
      <Route path="/activity" element={<ActivityScreen reviewer={reviewer} />} />
      <Route path="*" element={<NotBuiltScreen what="This page" />} />
    </Routes>
  );
}
