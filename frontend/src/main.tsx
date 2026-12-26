import { createRoot } from "react-dom/client";
import "@fontsource-variable/mona-sans/standard.css";
import "@fontsource/b612-mono/latin-400.css";
import "@fontsource/b612-mono/latin-700.css";
import "./styles/tokens.css";
import "./styles/ui.css";
import "./styles/pages.css";
import "./styles/app.css";
import { App } from "./App";
import { watchInstall } from "./lib/install";

watchInstall();
createRoot(document.getElementById("root")!).render(<App />);
