import { defineConfig, devices } from "@playwright/test";

const PYTHON = process.env.PYTHON ?? "python";

/** A controller with sample tasks, one that is away, and the built dashboard in front of them. */
export default defineConfig({
  testDir: "e2e",
  // The tests change the sample tasks, each its own.
  workers: 1,
  timeout: 15_000,
  use: { baseURL: "http://127.0.0.1:3100", timezoneId: "Asia/Kolkata" },
  projects: [{ name: "phone", use: devices["Pixel 7"] }],
  webServer: [
    {
      command: `${PYTHON} -m tests.demo --port 8190`,
      cwd: "..",
      url: "http://127.0.0.1:8190/healthz",
    },
    {
      command: `npm start`,
      url: "http://127.0.0.1:3100/sign-in",
      env: {
        PORT: "3100",
        FORGEZ_CONTROLLERS: "pilot=http://127.0.0.1:8190,away=http://127.0.0.1:1",
      },
    },
  ],
});
