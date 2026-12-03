import React from "react";
import { createRoot } from "react-dom/client";
import "./styles/editorial.css";
import { installAdminPluginHost } from "./lib/pluginHost";
import { App } from "./App";

installAdminPluginHost();

const rootEl = document.getElementById("admin-root");
if (rootEl) {
  createRoot(rootEl).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>
  );
}
