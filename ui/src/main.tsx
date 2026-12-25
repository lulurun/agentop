import "@fontsource/ibm-plex-sans/400.css";
import "@fontsource/ibm-plex-sans/500.css";
import "@fontsource/ibm-plex-sans/600.css";
import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/700.css";
import { createRoot } from "react-dom/client";
import { AppBoundary, AppFailure } from "./components/AppRecovery";
import "./styles.css";

// A UI build replaces every chunk, so a page loaded before it can't load the ones it
// loads lazily, such as the viewer's. Reload to get the new build; not in a loop.
const RELOADED_KEY = "agentop.chunkReload";
window.addEventListener("vite:preloadError", (event) => {
  try {
    if (Date.now() - Number(sessionStorage.getItem(RELOADED_KEY) ?? 0) < 30_000) return;
    sessionStorage.setItem(RELOADED_KEY, String(Date.now()));
  } catch {
    return; // without storage a missing chunk would reload forever
  }
  event.preventDefault();
  location.reload();
});

const root = createRoot(document.getElementById("root")!);

async function startTheme() {
  try {
    const [{ themeRuntime }, { loadSettings }] = await Promise.all([import("./theme/runtime"), import("./settings")]);
    themeRuntime.start(loadSettings().theme);
  } catch (error) {
    // The app is usable with the stylesheet's own colours.
    console.error("The theme failed to start", error);
  }
}

// The app and the store load here, not as imports of this file, so a failure while they load shows the recovery screen.
async function start() {
  try {
    const theme = startTheme();
    const [{ App }, { agentop }] = await Promise.all([import("./components/App"), import("./store")]);
    await theme;
    Object.defineProperty(window, "agentop", { value: agentop });
    root.render(
      <AppBoundary>
        <App />
      </AppBoundary>,
    );
  } catch (error) {
    console.error("The app failed to load", error);
    // A module that threw while loading stays failed, so there is nothing to retry: only Reload.
    root.render(<AppFailure failure={{ error, stack: null }} />);
  }
}

void start();
