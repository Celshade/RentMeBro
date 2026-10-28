import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

/**
 * Env vars every build must have; none has a safe fallback.
 * `VITE_STRIPE_PUBLISHABLE_KEY` is not required while Stripe is
 * disabled (v0.1); add it back when re-enabling.
 */
const REQUIRED_ENV_VARS = ["VITE_API_BASE_URL"] as const;

// https://vite.dev/config/
export default defineConfig(({ command, mode }) => {
  if (command === "build") {
    const env = loadEnv(mode, process.cwd(), "VITE_");
    const missing = REQUIRED_ENV_VARS.filter((key) => !env[key]);
    if (missing.length > 0) {
      throw new Error(
        `Missing required env var(s) for production build: ` +
          `${missing.join(", ")}. Without these the bundle would ship ` +
          `with an undefined API endpoint.`,
      );
    }
  }

  return {
    plugins: [react()],
  };
});
