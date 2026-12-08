import { useEffect, useState } from "react";

import { getBackendVersion } from "./api/client";
import { AdminGate } from "./components/AdminGate";
import { NavDock } from "./components/NavDock";
import { useBackgroundWorkKeepalive } from "./hooks/useBackgroundWorkKeepalive";
import { useIsLoggedIn } from "./hooks/useIsLoggedIn";
import { CalibrationDisagreementsPage } from "./pages/CalibrationDisagreementsPage";
import { CalibrationLabelingPage } from "./pages/CalibrationLabelingPage";
import { ContextExpansionDevPage } from "./pages/ContextExpansionDevPage";
import { DesignPage } from "./pages/DesignPage";
import { EvaluationImportPage } from "./pages/EvaluationImportPage";
import { EvaluationRunPage } from "./pages/EvaluationRunPage";
import { EvaluationSetPage } from "./pages/EvaluationSetPage";
import { HomePage } from "./pages/HomePage";
import { JobsPage } from "./pages/JobsPage";
import { LoginPage } from "./pages/LoginPage";
import { PublicHomePage } from "./pages/PublicHomePage";
import { ResearchPage } from "./pages/ResearchPage";
import { logger } from "./utils/logger";
import { isAdminRoute, matchRoute, type Route } from "./utils/routing";

function CurrentPage({ route }: { route: Route }) {
  switch (route.tab) {
    case "public":
      return <PublicHomePage />;
    case "login":
      return <LoginPage />;
    case "new":
      return <HomePage />;
    case "all":
      return <JobsPage jobId={route.jobId} />;
    case "import":
      return <EvaluationImportPage />;
    case "sets":
      return <ResearchPage />;
    case "set":
      return <EvaluationSetPage key={route.setId} setId={route.setId} />;
    case "run":
      return <EvaluationRunPage runId={route.runId} />;
    case "contextExpansionDev":
      return <ContextExpansionDevPage runId={route.runId} />;
    case "calibrationDev":
      return <CalibrationLabelingPage />;
    case "calibrationDisagreementsDev":
      return <CalibrationDisagreementsPage />;
  }
}

function App() {
  const [pathname, setPathname] = useState(window.location.pathname);
  const route = matchRoute(pathname);
  const isLoggedIn = useIsLoggedIn();
  const [backendSha, setBackendSha] = useState("");
  useBackgroundWorkKeepalive();

  useEffect(() => {
    const onPop = () => setPathname(window.location.pathname);
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  useEffect(() => {
    let isMounted = true;
    getBackendVersion()
      .then(({ git_sha }) => {
        if (isMounted) setBackendSha(git_sha);
      })
      .catch((error: unknown) => {
        logger.warn("backend version unavailable", { error });
      });
    return () => {
      isMounted = false;
    };
  }, []);

  // Reference gallery for the design system; deliberately outside the app chrome.
  if (import.meta.env.DEV && window.location.pathname.startsWith("/design")) {
    return <DesignPage />;
  }

  return (
    <div className="relative min-h-screen overflow-x-clip">
      {isAdminRoute(route) ? (
        <AdminGate>
          <NavDock route={route} isLoggedIn={isLoggedIn} />
          <CurrentPage route={route} />
          <span className="fixed bottom-1 left-2 select-none text-caption text-mute">
            front #{__COMMIT_HASH__} · back #{backendSha || "?"}
          </span>
        </AdminGate>
      ) : (
        <CurrentPage route={route} />
      )}
    </div>
  );
}

export default App;
