import { StrictMode } from "react"
import { createRoot } from "react-dom/client"
import { BrowserRouter } from "react-router"
import "./index.css"
import App from "./App.tsx"
import { startTheme } from "@/shared/lib/theme"

// index.html paints the saved appearance before the first paint; this keeps
// it in sync and follows the system while System is chosen.
startTheme()

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </StrictMode>
)
